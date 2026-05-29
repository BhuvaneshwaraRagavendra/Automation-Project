"""
job_queue.py — SQLite-backed persistent job queue for contact automation.

Replaces the in-memory queue so that:
  - Runs resume after a crash (pending jobs survive restart)
  - Successful URLs are never re-submitted across runs
  - Every job's lifecycle is fully auditable

Schema (jobs table):
  url         TEXT PRIMARY KEY
  domain      TEXT             — normalised domain for rate-limiting
  status      TEXT             — pending | processing | success | failed | skipped
  attempts    INTEGER
  error       TEXT
  contact_url TEXT
  run_id      TEXT             — which automation session last touched this
  updated_at  TEXT             — ISO timestamp of last status change
"""

import sqlite3
import logging
import time
import re
from pathlib import Path
from datetime import datetime
from typing import Optional, List, Tuple
from urllib.parse import urlparse
import threading

logger = logging.getLogger(__name__)

DB_PATH = Path("results") / "jobs.db"


def _domain(url: str) -> str:
    """Extract normalised domain (no www) from URL."""
    try:
        host = urlparse(url).hostname or url
        return re.sub(r'^www\.', '', host.lower())
    except Exception:
        return url.lower()


class JobQueue:
    """
    Thread-safe SQLite-backed job queue.

    Usage:
        jq = JobQueue()
        jq.load_urls(["https://a.com", "https://b.com"])
        url = jq.claim_next()          # atomically set status=processing
        jq.mark_success(url, contact_url)
        jq.mark_failed(url, error_msg)
    """

    def __init__(self, db_path: Path = DB_PATH, run_id: str = ""):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        self._lock = threading.Lock()
        self._init_db()

    # ──────────────────────────────────────────────────────────────────────
    # Setup
    # ──────────────────────────────────────────────────────────────────────

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")   # concurrent readers while writer runs
        conn.execute("PRAGMA synchronous=NORMAL") # safe + fast
        return conn

    def _init_db(self):
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    url         TEXT PRIMARY KEY,
                    domain      TEXT,
                    status      TEXT DEFAULT 'pending',
                    attempts    INTEGER DEFAULT 0,
                    error       TEXT,
                    contact_url TEXT,
                    run_id      TEXT,
                    updated_at  TEXT
                )
            """)
            c.execute("CREATE INDEX IF NOT EXISTS idx_status ON jobs(status)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_domain ON jobs(domain)")

    # ──────────────────────────────────────────────────────────────────────
    # Load
    # ──────────────────────────────────────────────────────────────────────

    def load_urls(self, urls: List[str], skip_successful: bool = True):
        """
        Insert URLs as pending jobs. Idempotent:
          - Already-pending or already-failed URLs are left unchanged.
          - Already-successful URLs are skipped (never resubmit).
          - Duplicate URLs in the input list are deduplicated by domain.
        Returns (inserted, skipped_already_done) counts.
        """
        inserted = 0
        skipped = 0

        # Deduplicate by normalised domain (not just exact URL)
        seen_domains: set = set()
        deduped: List[str] = []
        for url in urls:
            d = _domain(url)
            if d not in seen_domains:
                seen_domains.add(d)
                deduped.append(url)

        with self._lock:
            with self._conn() as conn:
                for url in deduped:
                    dom = _domain(url)
                    try:
                        if skip_successful:
                            # Don't overwrite successful jobs
                            conn.execute("""
                                INSERT INTO jobs (url, domain, status, updated_at)
                                VALUES (?, ?, 'pending', ?)
                                ON CONFLICT(url) DO UPDATE SET
                                    status = CASE WHEN status = 'success' THEN 'success' ELSE 'pending' END,
                                    domain = excluded.domain
                            """, (url, dom, datetime.now().isoformat()))
                        else:
                            conn.execute("""
                                INSERT OR IGNORE INTO jobs (url, domain, status, updated_at)
                                VALUES (?, ?, 'pending', ?)
                            """, (url, dom, datetime.now().isoformat()))
                        inserted += 1
                    except Exception as e:
                        logger.warning(f"JobQueue insert error for {url}: {e}")

        logger.info(f"JobQueue: {inserted} URLs loaded ({len(urls) - len(deduped)} domain-dupes removed)")
        return inserted, skipped

    # ──────────────────────────────────────────────────────────────────────
    # Claim / Complete
    # ──────────────────────────────────────────────────────────────────────

    def claim_next(self) -> Optional[str]:
        """
        Atomically claim the next pending job.
        Returns the URL string, or None if queue is exhausted.
        """
        with self._lock:
            with self._conn() as conn:
                # Stale 'processing' jobs (previous crash) → reset to pending
                conn.execute("""
                    UPDATE jobs SET status='pending', updated_at=?
                    WHERE status='processing'
                    AND updated_at < datetime('now', '-5 minutes')
                """, (datetime.now().isoformat(),))

                row = conn.execute("""
                    SELECT url FROM jobs
                    WHERE status = 'pending'
                    ORDER BY rowid ASC
                    LIMIT 1
                """).fetchone()

                if not row:
                    return None

                url = row[0]
                conn.execute("""
                    UPDATE jobs SET status='processing', run_id=?, updated_at=?,
                                    attempts = attempts + 1
                    WHERE url = ?
                """, (self.run_id, datetime.now().isoformat(), url))
                return url

    def mark_success(self, url: str, contact_url: str = ""):
        with self._lock:
            with self._conn() as conn:
                conn.execute("""
                    UPDATE jobs SET status='success', contact_url=?, error=NULL, updated_at=?
                    WHERE url=?
                """, (contact_url, datetime.now().isoformat(), url))

    def mark_failed(self, url: str, error: str = ""):
        with self._lock:
            with self._conn() as conn:
                conn.execute("""
                    UPDATE jobs SET status='failed', error=?, updated_at=?
                    WHERE url=?
                """, (str(error)[:500], datetime.now().isoformat(), url))

    def mark_skipped(self, url: str, reason: str = ""):
        with self._lock:
            with self._conn() as conn:
                conn.execute("""
                    UPDATE jobs SET status='skipped', error=?, updated_at=?
                    WHERE url=?
                """, (reason[:200], datetime.now().isoformat(), url))

    # ──────────────────────────────────────────────────────────────────────
    # Stats & Reporting
    # ──────────────────────────────────────────────────────────────────────

    def stats(self) -> dict:
        """Return counts by status."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT status, COUNT(*) FROM jobs GROUP BY status
            """).fetchall()
        result = {r[0]: r[1] for r in rows}
        result["total"] = sum(result.values())
        return result

    def pending_count(self) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='pending'"
            ).fetchone()[0]

    def success_urls(self) -> List[Tuple[str, str]]:
        """Return list of (url, contact_url) for all successes."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT url, contact_url FROM jobs WHERE status='success' ORDER BY updated_at DESC"
            ).fetchall()

    def failed_urls(self) -> List[Tuple[str, str]]:
        """Return list of (url, error) for all failures."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT url, error FROM jobs WHERE status='failed' ORDER BY updated_at DESC"
            ).fetchall()

    def error_breakdown(self) -> dict:
        """Group failures by error message category."""
        with self._conn() as conn:
            rows = conn.execute("""
                SELECT
                    CASE
                        WHEN error LIKE '%No contact page%'       THEN 'No contact page found'
                        WHEN error LIKE '%Captcha%'               THEN 'Captcha (needs API key)'
                        WHEN error LIKE '%Form not found%'        THEN 'No form on page'
                        WHEN error LIKE '%No form fields%'        THEN 'No fields extracted'
                        WHEN error LIKE '%submission failed%'     THEN 'Submit button failed'
                        WHEN error LIKE '%No success indicators%' THEN 'Submitted (no confirmation)'
                        WHEN error LIKE '%sgcaptcha%'             THEN 'IP blocked by server'
                        WHEN error LIKE '%timeout%'               THEN 'Timeout'
                        WHEN error LIKE '%mailto%'                THEN 'Mailto only'
                        WHEN error IS NULL OR error = ''          THEN 'Unknown'
                        ELSE 'Other: ' || SUBSTR(error, 1, 40)
                    END AS category,
                    COUNT(*) AS cnt
                FROM jobs WHERE status = 'failed'
                GROUP BY category ORDER BY cnt DESC
            """).fetchall()
        return {r[0]: r[1] for r in rows}

    def reset_failed(self):
        """Reset all failed jobs back to pending so they can be retried."""
        with self._lock:
            with self._conn() as conn:
                conn.execute("""
                    UPDATE jobs SET status='pending', error=NULL, updated_at=?
                    WHERE status='failed'
                """, (datetime.now().isoformat(),))

    def export_success_csv(self, path: str):
        """Export successful submissions to CSV."""
        import csv
        rows = self.success_urls()
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['url', 'contact_url', 'updated_at'])
            for url, contact_url in rows:
                w.writerow([url, contact_url or '', ''])
        logger.info(f"Exported {len(rows)} successes to {path}")

    def export_failed_csv(self, path: str):
        """Export failed URLs to CSV (can be re-uploaded for retry)."""
        import csv
        rows = self.failed_urls()
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['url', 'error'])
            for url, error in rows:
                w.writerow([url, error or ''])
        logger.info(f"Exported {len(rows)} failures to {path}")
