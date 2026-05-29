#!/usr/bin/env python3
"""
Main Contact Automation Workflow (PRODUCTION)

✔ ALL original features preserved
✔ UI-compatible worker model
✔ undetected_chromedriver (stealth-safe)
✔ Windows 8.1 + Chrome 109 AND Chrome 143 supported
✔ No silent worker failures
✔ Passes detection checklist
"""

import csv
import os
import time
import json
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any
import sys
import threading
import queue
import subprocess
import re

import socket
import undetected_chromedriver as uc
import tempfile
import shutil

from .contact_page_finder import ContactPageFinder
from .contact_page_analyzer import ContactPageAnalyzer
from .stealth import stealth_driver
from .rate_limiter import DomainRateLimiter
from .job_queue import JobQueue

# -------------------------------------------------
# LOGGING (PRESERVED)
# -------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        RotatingFileHandler("contact_automation.log", maxBytes=10*1024*1024, backupCount=5),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

# -------------------------------------------------
# GLOBAL LOCKS (CRITICAL FIX)
# -------------------------------------------------
chrome_patch_lock = threading.Lock()

# -------------------------------------------------
# CHROME VERSION DETECTION (CRITICAL FIX)
# -------------------------------------------------
def get_chrome_major_version():
    """
    Detect installed Chrome major version on Windows.
    Works for Chrome 109, 143, etc.
    """
    try:
        output = subprocess.check_output(
            r'reg query "HKEY_CURRENT_USER\Software\Google\Chrome\BLBeacon" /v version',
            shell=True,
            stderr=subprocess.DEVNULL
        ).decode()

        match = re.search(r'REG_SZ\s+([\d.]+)', output)
        if match:
            return int(match.group(1).split('.')[0])
    except Exception:
        pass

    return 109  # safe fallback


class ContactAutomationManager:
    """Main manager class that orchestrates the entire workflow (PRODUCTION SAFE)."""

    def __init__(
        self,
        data,
        headless: bool = True,
        delay_between_sites: int = 2,
        workers: int = 3,
        restart_every: int = 7,
        captcha_api_key: str = "",
        stage_callback=None,
    ):
        # ── GUARD: ensure delay is always a valid float, never None ──────────
        try:
            delay_between_sites = float(delay_between_sites or 2)
        except (TypeError, ValueError):
            delay_between_sites = 2.0
        # stage_callback(url, stage, message) — called at each processing milestone.
        # app.py sets this to emit 'site_activity' WebSocket events so the dashboard
        # updates in real-time instead of only at the start and end of each site.
        self.stage_callback = stage_callback
        self.headless = headless
        self.max_sites_per_driver = restart_every
        self.delay_between_sites = delay_between_sites
        self.workers = max(1, workers)
        self.captcha_api_key = captcha_api_key

        # Results tracking — per-result CSV writes handled by app.py workers;
        # we only keep aggregate statistics here to avoid O(n) memory growth.
        self.data = data
        self.statistics = {
            "total": 0, "successful": 0, "failed": 0,
            "email_contacts": 0, "form_contacts": 0,
            "captcha_contacts": 0, "no_contacts": 0,
        }

        self.timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Single results directory — no per-run grade_ folders
        self.output_dir = Path("results")
        self.output_dir.mkdir(exist_ok=True)

        # Thread-safe queue & lock
        self.website_queue = queue.Queue()
        self.lock = threading.Lock()

        # Persistent SQLite job queue — replaces the old submitted_done.txt
        run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.job_queue = JobQueue(run_id=run_id)

        # Per-domain rate limiter shared across all workers
        # 45s gap → same domain can't be hit more than once per 45s per run
        self.rate_limiter = DomainRateLimiter(min_gap_seconds=45.0)

        # Keep the old done-file for backwards compatibility (not actively used now)
        self._done_file = Path("results") / "submitted_done.txt"
        self._submitted_urls: set = self._load_done_urls()

    # -------------------------------------------------
    # STAGE CALLBACK HELPER
    # -------------------------------------------------
    def _emit_stage(self, url: str, stage: str, message: str):
        """Fire the stage callback safely (non-fatal if it throws)."""
        if self.stage_callback:
            try:
                self.stage_callback(url, stage, message)
            except Exception:
                pass

    # -------------------------------------------------
    # DEDUPLICATION HELPERS
    # -------------------------------------------------
    def _load_done_urls(self) -> set:
        """Load the set of URLs that were already successfully submitted."""
        done = set()
        if self._done_file.exists():
            try:
                with open(self._done_file, "r", encoding="utf-8") as f:
                    for line in f:
                        url = line.strip()
                        if url:
                            done.add(url)
                logger.info(f"Dedup: loaded {len(done)} previously-submitted URLs from {self._done_file}")
            except Exception as e:
                logger.warning(f"Could not read done file: {e}")
        return done

    def _mark_done(self, url: str):
        """Append a successfully-submitted URL to the done file (thread-safe)."""
        with self.lock:
            self._submitted_urls.add(url)
            try:
                with open(self._done_file, "a", encoding="utf-8") as f:
                    f.write(url + "\n")
            except Exception as e:
                logger.warning(f"Could not write to done file: {e}")

    # -------------------------------------------------
    # DRIVER CREATION (FIXED & DUAL-ENV SAFE)
    # -------------------------------------------------
    def create_driver(self, worker_id: int):
        logger.info(f"Worker {worker_id}: Creating driver")

        chrome_major = get_chrome_major_version()
        options = uc.ChromeOptions()

        if self.headless:
            if chrome_major >= 112:
                options.add_argument("--headless=new")
            else:
                options.add_argument("--headless")   # Chrome 109 (Windows 8) syntax

        # ── GPU stability flags (ALL modes) ──────────────────────────────────
        # Multiple visible Chrome windows compete for GPU memory. The result is
        # one or more windows going completely black mid-session. Forcing CPU
        # rendering avoids this at negligible performance cost for web scraping.
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-gpu-sandbox")
        options.add_argument("--use-gl=swiftshader")          # CPU-based OpenGL
        options.add_argument("--disable-accelerated-2d-canvas")
        options.add_argument("--disable-features=VizDisplayCompositor")

        # ── CRITICAL: each worker needs its own isolated Chrome profile ──────────
        # Without this, Chrome detects multiple instances using the same profile
        # and kills the duplicate windows → "no such window: target window already closed"
        user_data_dir = tempfile.mkdtemp(prefix=f"chrome_w{worker_id}_")
        options.add_argument(f"--user-data-dir={user_data_dir}")

        options.add_argument("--window-size=1920,1080")
        options.add_argument("--disable-notifications")
        options.add_argument("--disable-popup-blocking")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-background-timer-throttling")
        options.add_argument("--disable-backgrounding-occluded-windows")
        options.add_argument("--disable-renderer-backgrounding")
        options.add_argument('--ignore-certificate-errors')
        options.add_argument('--ignore-ssl-errors')
        options.add_argument('--allow-running-insecure-content')
        options.add_argument(
            f"user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            f"AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{chrome_major}.0.0.0 Safari/537.36"
        )

        # ── Suppress "Open with" / external-protocol dialogs ─────────────────
        # Without this, clicking a mailto: or tel: link opens an OS dialog that
        # freezes the browser until the user dismisses it.
        options.add_argument("--disable-features=ExternalProtocolDialog")
        try:
            options.add_experimental_option("prefs", {
                # Block OS-level protocol handlers (mail client, Skype, WhatsApp, etc.)
                "protocol_handler.excluded_schemes": {
                    "mailto": True,
                    "tel":    True,
                    "skype":  True,
                },
                # Prevent download prompts from appearing
                "download.prompt_for_download": False,
                "profile.default_content_setting_values.automatic_downloads": 2,
            })
        except Exception:
            pass   # undetected_chromedriver may strip experimental options — not fatal

        # 'eager' page load strategy: proceed as soon as DOM is ready (DOMContentLoaded),
        # without waiting for all images/stylesheets/fonts to finish loading.
        # This prevents the driver from hanging on sites with slow CDN resources.
        options.page_load_strategy = 'eager'

        with chrome_patch_lock:
            driver = uc.Chrome(
                options=options,
                version_main=chrome_major,
                use_subprocess=True
            )

        # 15s page-load timeout — fits inside the 40s per-site hard limit.
        # With 'eager' strategy the driver proceeds as soon as DOM is ready,
        # so this only fires on truly hung or extremely slow servers.
        driver.set_page_load_timeout(15)
        # Store temp dir on driver object so worker_thread can clean it up on quit
        driver._temp_user_data_dir = user_data_dir

        # Apply anti-fingerprint stealth patches before any page load
        stealth_driver(driver)

        logger.info(f"Worker {worker_id}: Driver ready (profile: {user_data_dir})")
        return driver

    # -------------------------------------------------
    # CSV READING (PRESERVED)
    # -------------------------------------------------
    def read_websites_from_csv(self, csv_file="websites.csv") -> List[str]:
        websites = []
        with open(csv_file, "r", newline="", encoding="utf-8") as f:
            reader = csv.reader(f)
            for row in reader:
                if row and row[0].strip() and not row[0].startswith("#"):
                    websites.append(row[0].strip())

        logger.info(f"Read {len(websites)} websites from {csv_file}")
        return websites

    # -------------------------------------------------
    # PROCESS SINGLE WEBSITE (THREAD-SAFE FIX)
    # -------------------------------------------------
    def process_single_website(self, url: str, driver) -> Dict[str, Any]:
        result = {
            "url": url,
            "timestamp": datetime.now().isoformat(),
            "contact_found": False,
            "contact_type": None,
            "contact_url": None,
            "processing_stage": None,
            "success": False,
            "error": None,
            "details": {},
        }

        try:
            # ── DNS pre-validation — fail fast on unreachable domains ────────
            # A full finder + browser cycle wastes 60s on domains that don't resolve.
            # This 3-second DNS check catches them instantly.
            # NOTE: We use a thread with timeout instead of socket.setdefaulttimeout()
            # because setdefaulttimeout is GLOBAL — setting it in one thread affects
            # all threads and causes race conditions in multi-worker setups.
            try:
                from urllib.parse import urlparse as _urlparse
                _host = _urlparse(url if '://' in url else f'https://{url}').hostname or url
                _host = _host[4:] if _host.startswith('www.') else _host

                _dns_ok = [False]
                def _dns_check(_h=_host, _box=_dns_ok):
                    try:
                        socket.getaddrinfo(_h, 443, socket.AF_UNSPEC, socket.SOCK_STREAM)
                        _box[0] = True
                    except Exception:
                        pass

                _dt = threading.Thread(target=_dns_check, daemon=True)
                _dt.start()
                _dt.join(timeout=3)

                if not _dns_ok[0]:
                    result["error"] = f"DNS resolution failed: {_host}"
                    self._emit_stage(url, "failed", f"❌ Domain unreachable: {_host}")
                    with self.lock:
                        self.statistics["no_contacts"] += 1
                    return result
            except Exception:
                pass  # DNS check itself failed — proceed anyway

            logger.info(f"Stage 1 - Finding contact page for: {url}")
            result["processing_stage"] = "finding_contact"
            self._emit_stage(url, "finding", "🔍 Searching for contact page...")

            # ContactPageFinder uses requests (not Selenium) — completely separate
            # from the browser driver.  Timeouts: 8s page fetch, 4s per path probe.
            # The concurrent path prober caps wall-clock at 10s regardless of path count.
            # We wrap the entire find() call in a 15s thread timeout as an absolute
            # backstop against kernel-level TCP hangs that ignore socket timeouts.
            finder = ContactPageFinder(timeout=8, probe_timeout=4)
            contact_url = None
            _finder_result = []

            def _run_finder(_f=finder, _u=url, _box=_finder_result):
                try:
                    _box.append(_f.find(_u))
                except Exception as fe:
                    logger.debug(f"Finder exception for {_u}: {fe}")
                    _box.append(None)
                finally:
                    try:
                        _f.close()
                    except Exception:
                        pass

            _ft = threading.Thread(target=_run_finder, daemon=True)
            _ft.start()
            _ft.join(timeout=15)   # hard 15s cap on the entire finder step

            if _ft.is_alive():
                logger.warning(f"Contact page finder timed out for {url} after 15s")
                result["error"] = "Contact finder timeout"
                self._emit_stage(url, "failed", "❌ Finder timed out")
                with self.lock:
                    self.statistics["no_contacts"] += 1
                return result

            contact_url = _finder_result[0] if _finder_result else None

            # Guard: no contact page found
            if not contact_url:
                result["error"] = "No contact page found"
                self._emit_stage(url, "failed", "❌ No contact page found")
                with self.lock:
                    self.statistics["no_contacts"] += 1
                return result

            # Guard: mailto: link — skip (no form to fill)
            if contact_url.lower().startswith('mailto:'):
                result["error"] = "mailto-only contact (no form)"
                result["contact_url"] = contact_url
                self._emit_stage(url, "skipped", "⏭ mailto: only — no web form")
                with self.lock:
                    self.statistics["no_contacts"] += 1
                return result

            # Guard: non-HTTP scheme would hang the browser
            if not contact_url.lower().startswith('http'):
                result["error"] = f"Non-navigable URL scheme: {contact_url}"
                self._emit_stage(url, "skipped", f"⏭ Non-HTTP scheme: {contact_url[:40]}")
                with self.lock:
                    self.statistics["no_contacts"] += 1
                return result

            # Guard: server-side IP-block challenge page (sgcaptcha, etc.)
            if '.well-known/sgcaptcha' in contact_url or '.well-known/captcha' in contact_url:
                result["error"] = "Server IP block (sgcaptcha) — no form reachable"
                self._emit_stage(url, "skipped", "⛔ IP-blocked by server")
                with self.lock:
                    self.statistics["no_contacts"] += 1
                return result

            self._emit_stage(url, "navigating", f"🌐 Navigating → {contact_url[:60]}")

            # Rate limit: enforce minimum gap between requests to the same domain
            self.rate_limiter.wait(contact_url)

            try:
                driver.get(contact_url)
            except Exception as nav_err:
                # TimeoutException (page load > 15s) is acceptable — with eager
                # load strategy the DOM is already ready; just stop and continue.
                err_str = str(nav_err)
                if "timeout" in err_str.lower():
                    logger.warning(f"Page load timeout for {contact_url} — continuing with partial page")
                    self._emit_stage(url, "navigating", "⚠ Page load slow — continuing")
                elif "unexpected alert" in err_str.lower():
                    # JS alert fired during page load — dismiss it and continue
                    try:
                        from selenium.webdriver.common.alert import Alert
                        Alert(driver).dismiss()
                    except Exception:
                        pass
                    logger.debug(f"Dismissed alert during navigation to {contact_url}")
                elif any(x in err_str.lower() for x in
                         ("no such window", "session deleted", "invalid session",
                          "chrome not reachable", "disconnected")):
                    # Driver is dead — bubble up so the worker recreates it
                    result["error"] = f"Driver session lost during navigation"
                    self._emit_stage(url, "failed", "❌ Browser session lost")
                    raise RuntimeError("Driver session lost") from nav_err
                else:
                    result["error"] = f"Navigation failed: {nav_err}"
                    self._emit_stage(url, "failed", "❌ Navigation failed")
                    with self.lock:
                        self.statistics["failed"] += 1
                    return result

            # Stop any still-loading resources (fonts, analytics, etc.)
            try:
                driver.execute_script("window.stop();")
            except Exception:
                pass

            # Dismiss any JS alert that fired on page load
            try:
                from selenium.webdriver.common.alert import Alert
                Alert(driver).dismiss()
                logger.debug(f"Dismissed post-load alert for {contact_url}")
            except Exception:
                pass

            # Close stray tabs opened on page load (3s timeout to prevent hang)
            _tabs_done = threading.Event()
            def _close_tabs(_d=driver, _ev=_tabs_done):
                try:
                    handles = _d.window_handles
                    if len(handles) > 1:
                        main_handle = handles[0]
                        for h in handles[1:]:
                            try:
                                _d.switch_to.window(h)
                                _d.close()
                            except Exception:
                                pass
                        _d.switch_to.window(main_handle)
                except Exception:
                    pass
                _ev.set()
            _tab_t = threading.Thread(target=_close_tabs, daemon=True)
            _tab_t.start()
            _tab_t.join(timeout=3)

            # ── Dismiss any JS alert/confirm/prompt that appeared on page load ──
            # An unhandled alert blocks ALL Selenium calls — looks like a hang.
            try:
                from selenium.webdriver.common.alert import Alert
                Alert(driver).dismiss()
            except Exception:
                pass

            # ── Parked / for-sale / marketplace / suspended domain detection ──
            try:
                landed_url = driver.current_url.lower()
                page_title = (driver.title or "").lower()
                _PARKED_HOSTS = (
                    # Domain parking / for-sale pages
                    'forsale.godaddy.com', 'sedoparking.com', 'parkingcrew.net',
                    'afternic.com', 'dan.com/buy-domain', 'hugedomains.com',
                    'squadhelp.com', 'undeveloped.com', 'bodis.com', 'sav.com',
                    'parkedpages.com', 'domainsbyproxy.com', 'namebright.com',
                    'name.com/domain/', 'dynadot.com/domain/', 'uniregistry.com',
                    'domainmarket.com', 'epik.com/domains/', 'porkbun.com/market',
                    'brandbucket.com', 'brandpa.com', 'namerific.com',
                    # Freelance marketplace pages (no contact form to fill)
                    'fiverr.com', 'upwork.com', 'freelancer.com', 'guru.com',
                    'toptal.com', 'people-per-hour.com', 'bark.com',
                    # Domain auction / marketplace
                    'flippa.com', 'sedo.com', 'namecheap.com/domains/marketplace',
                    # Social / portfolio-only pages that redirect
                    'linktree.com', 'linktr.ee', 'about.me',
                    # Hosting "account suspended" pages
                    'bluehost.com/cgi/suspension', 'hostgator.com/suspension',
                    'siteground.com/suspended',
                )
                _PARKED_TITLES = (
                    'domain for sale', 'buy this domain', 'domain is for sale',
                    'buy domain', 'parked domain', 'domain has expired',
                    'domain name for sale', 'this domain may be for sale',
                    'website coming soon', 'under construction',
                    'account suspended', 'account has been suspended',
                    'site suspended', 'hosting suspended',
                    'this site can\'t be reached', 'err_name_not_resolved',
                    '404 - not found', 'page not found',
                    # Fiverr gig / profile pages
                    "i'll ", "i will ", "fiverr",
                )
                # Also detect by page body text for ultra-fast skip
                _PARKED_BODY_SIGNALS = (
                    'this domain is for sale',
                    'this domain may be for sale',
                    'buy this domain',
                    'domain has expired',
                    'account has been suspended',
                    'this account has been suspended',
                    'bandwidth limit exceeded',
                    'this site is currently unavailable',
                )
                is_parked = (
                    any(h in landed_url for h in _PARKED_HOSTS) or
                    any(t in page_title for t in _PARKED_TITLES)
                )
                if not is_parked:
                    try:
                        body_text = driver.execute_script(
                            "return (document.body && document.body.innerText || '').substring(0,800).toLowerCase();"
                        ) or ""
                        is_parked = any(s in body_text for s in _PARKED_BODY_SIGNALS)
                    except Exception:
                        pass

                if is_parked:
                    logger.info(f"Parked/marketplace/suspended page for {url} — skipping")
                    result["error"] = "Parked/marketplace/suspended page — no contact form"
                    self._emit_stage(url, "skipped", "⏭ Parked/marketplace page — skipping")
                    with self.lock:
                        self.statistics["no_contacts"] += 1
                    return result
            except Exception:
                pass

            # ── HTTP error page detection (4xx / 5xx) ─────────────────────────
            try:
                status_signals = driver.execute_script("""
                    var t = (document.title || '').toLowerCase();
                    var b = (document.body && document.body.innerText || '').substring(0, 200).toLowerCase();
                    if (t.includes('404') || t.includes('not found') ||
                        t.includes('403') || t.includes('forbidden') ||
                        t.includes('500') || t.includes('error') ||
                        b.includes('404 not found') || b.includes('page not found') ||
                        b.includes('403 forbidden') || b.includes('access denied') ||
                        b.includes('500 internal server')) return true;
                    return false;
                """)
                if status_signals:
                    logger.info(f"HTTP error page detected for {contact_url} — skipping")
                    result["error"] = "HTTP error page (4xx/5xx)"
                    self._emit_stage(url, "skipped", "⏭ Error page — skipping")
                    with self.lock:
                        self.statistics["no_contacts"] += 1
                    return result
            except Exception:
                pass

            # ── Cloudflare / bot-protection wall detection ────────────────────
            # "Attention Required!" / "Just a moment..." = Cloudflare challenge.
            # These pages have no form — attempting to fill them wastes 40s and
            # always fails.  Detect and skip immediately.
            try:
                cf_blocked = driver.execute_script("""
                    var t = (document.title || '').toLowerCase();
                    var b = (document.body && document.body.innerText || '').substring(0, 500).toLowerCase();
                    return (
                        t === 'attention required! | cloudflare' ||
                        t === 'just a moment...' ||
                        t.includes('cloudflare') ||
                        b.includes('checking your browser') ||
                        b.includes('please enable javascript and cookies') ||
                        b.includes('ddos protection by cloudflare') ||
                        b.includes('sorry, you have been blocked') ||
                        b.includes('access denied') && b.includes('cloudflare') ||
                        b.includes('this page is not available in your region') ||
                        b.includes('your ip has been blocked')
                    );
                """)
                if cf_blocked:
                    logger.info(f"Cloudflare/bot-block wall on {contact_url} — skipping")
                    result["error"] = "Cloudflare bot-protection wall — no form reachable"
                    self._emit_stage(url, "skipped", "⛔ Bot-protection wall — skipping")
                    with self.lock:
                        self.statistics["no_contacts"] += 1
                    return result
            except Exception:
                pass

            result["contact_found"] = True
            result["contact_url"] = contact_url
            self._emit_stage(url, "filling", "📝 Contact page loaded — filling form...")

            logger.info(f"Stage 2 - Analyzing contact page: {contact_url}")
            result["processing_stage"] = "analyzing_contact"

            analyzer = ContactPageAnalyzer(driver, contact_url, self.data,
                                           output_dir=self.output_dir,
                                           captcha_api_key=self.captcha_api_key)
            success = analyzer.analyze_with_driver()
            result["success"] = bool(success)

            # Propagate the analyzer's specific failure reason into the result dict
            # so the dashboard shows why the form failed, not just "failed".
            if not success:
                reason = getattr(analyzer, 'last_failure_reason', None)
                if reason and not result.get("error"):
                    result["error"] = reason

            if success:
                self._emit_stage(url, "success", "✅ Form submitted successfully")
            else:
                err = result.get("error", "Form submission failed")
                self._emit_stage(url, "failed", f"❌ {err[:80]}")

            with self.lock:
                if success:
                    self.statistics["successful"] += 1
                    self._mark_done(url)
                    self.job_queue.mark_success(url, contact_url=result.get("contact_url", ""))
                else:
                    self.statistics["failed"] += 1
                    self.job_queue.mark_failed(url, result.get("error", ""))

            return result

        except Exception as e:
            result["error"] = str(e)
            self._emit_stage(url, "failed", f"❌ {str(e)[:80]}")
            with self.lock:
                self.statistics["failed"] += 1
            return result

        finally:
            # ── FIXED: tiny sleep only — don't block for the full delay here.
            # app.py's worker thread adds the inter-site delay AFTER the thread
            # returns, so sleeping the full delay here would push the total
            # time past the 90s per-site timeout and cause successful sites
            # to appear as "timed out".
            try:
                time.sleep(min(float(self.delay_between_sites or 0.5), 1.0))
            except Exception:
                pass

    # -------------------------------------------------
    # WORKER THREAD
    # -------------------------------------------------
    def worker_thread(self, worker_id: int):
        """
        Fixed Worker: Manages driver lifecycle per URL to prevent 'Untitled' windows.
        Ensures 5 workers = 5 active windows.
        """
        while True:
            try:
                url = self.website_queue.get_nowait()
            except queue.Empty:
                break
                
            logger.info(f"Worker {worker_id}: Processing {url}")
            site_start_time = time.time()
            driver = None
            
            try:
                # FIX: Create a fresh driver for EVERY site
                driver = self.create_driver(worker_id)
                
                # Start the processing task in a separate container to monitor time
                result_container = []
                def run_task():
                    try:
                        res = self.process_single_website(url, driver)
                        result_container.append(res)
                    except Exception as e:
                        logger.error(f"Worker {worker_id} process error: {e}")

                task_thread = threading.Thread(target=run_task)
                task_thread.start()
                
                # Hard 60s per-site wall-clock limit.
                # Budget: DNS (3s) + finder (≤15s) + nav (≤15s) + fill/submit (≤15s) + success (6s).
                task_thread.join(timeout=60)

                if task_thread.is_alive():
                    logger.warning(f"Worker {worker_id}: {url} exceeded 60s limit — moving to next site")
                    result = {"url": url, "success": False, "error": "Timeout — site took too long"}
                elif result_container:
                    result = result_container[0]
                else:
                    result = {"url": url, "success": False, "error": "Unknown Task Failure"}

            except Exception as e:
                logger.error(f"Worker {worker_id} setup error: {e}")
                result = {"url": url, "success": False, "error": str(e)}

            finally:
                # ✅ HARD CLOSE: Kill driver + Chrome process, never leave zombie tabs
                if driver:
                    # Get Chrome PID before quitting
                    _chrome_pid = None
                    try:
                        _svc = getattr(driver, 'service', None)
                        if _svc and getattr(_svc, 'process', None):
                            _chrome_pid = _svc.process.pid
                    except Exception:
                        pass

                    # Quit with 5s timeout — force-kill if hung
                    _quit_ev = threading.Event()
                    def _quit_driver(_d=driver, _ev=_quit_ev):
                        try:
                            _d.quit()
                        except Exception:
                            pass
                        finally:
                            _ev.set()
                    _qt = threading.Thread(target=_quit_driver, daemon=True)
                    _qt.start()
                    _qt.join(timeout=5)

                    if not _quit_ev.is_set() and _chrome_pid:
                        try:
                            subprocess.call(
                                ['taskkill', '/F', '/T', '/PID', str(_chrome_pid)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=5,
                            )
                        except Exception:
                            pass

                    # Clean up the isolated Chrome profile temp directory
                    try:
                        temp_dir = getattr(driver, '_temp_user_data_dir', None)
                        if temp_dir:
                            shutil.rmtree(temp_dir, ignore_errors=True)
                    except Exception:
                        pass

                result["worker_id"] = worker_id
                # Note: individual results are written to CSV by app.py per-result.
                # main.py only tracks aggregate statistics to avoid O(n) memory.
                self.website_queue.task_done()
                time.sleep(self.delay_between_sites)
                
    # SAVE RESULTS (PRESERVED)
    # -------------------------------------------------
    def save_results(self):
        """Save aggregate statistics only — individual results are in app.py's CSV files."""
        results_file = self.output_dir / f"stats_{self.timestamp}.json"
        with open(results_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "timestamp": self.timestamp,
                    "statistics": self.statistics,
                },
                f,
                indent=2,
            )
        logger.info(f"Statistics saved to {results_file}")
        return results_file

    # -------------------------------------------------
    # RUN (UI & CLI SAFE)
    # -------------------------------------------------
    def run(self, csv_file="websites.csv"):
        websites = self.read_websites_from_csv(csv_file)
        self.statistics["total"] = len(websites)

        # Load into persistent job queue (deduplicates by domain, skips previous successes)
        inserted, _ = self.job_queue.load_urls(websites, skip_successful=True)
        pending = self.job_queue.pending_count()
        logger.info(f"Job queue: {pending} pending jobs ({len(websites) - pending} already done / deduped)")

        # Fill in-memory queue from the SQLite-backed job queue
        for site in websites:
            if site in self._submitted_urls:
                continue
            self.website_queue.put(site)

        threads = []
        for i in range(self.workers):
            t = threading.Thread(target=self.worker_thread, args=(i,), daemon=True)
            t.start()
            threads.append(t)

        for t in threads:
            t.join()

        self.save_results()


# -------------------------------------------------
# CLI ENTRY (PRESERVED)
# -------------------------------------------------
def main():
    test_data = {
        "fullName": "John Doe",
        "email": "test@example.com",
        "companyName": "Test Company",
        "message": "Test message",
    }

    manager = ContactAutomationManager(
        data=test_data,
        headless=False,
        delay_between_sites=3,
        workers=1,
    )
    manager.run()


if __name__ == "__main__":
    main()
