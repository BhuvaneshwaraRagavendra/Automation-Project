"""
rate_limiter.py — Per-domain rate limiting for contact form automation.

Prevents hitting the same domain too frequently, which would:
  1. Trigger Cloudflare / PerimeterX rate-limit blocks
  2. Look like an obvious bot to the site operator
  3. Result in duplicate submissions if the same domain appears multiple times in the CSV

Thread-safe — multiple workers share one instance via the manager.
"""

import time
import threading
import logging
import re
from typing import Dict
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _domain(url: str) -> str:
    """Normalize URL to registered domain (strips www, path, port)."""
    try:
        host = urlparse(url).hostname or url
        return re.sub(r'^www\.', '', host.lower())
    except Exception:
        return url.lower()


class DomainRateLimiter:
    """
    Enforces a minimum gap between requests to the same domain.

    Usage:
        limiter = DomainRateLimiter(min_gap_seconds=45)
        limiter.wait(url)          # blocks if needed, then records access
        ...process site...
        # no explicit release needed
    """

    def __init__(self, min_gap_seconds: float = 45.0):
        """
        Args:
            min_gap_seconds: Minimum seconds between two requests to the same domain.
                             45s means a domain can only be hit ~2× per 90s window.
                             Increase to 90-120s to be very conservative.
        """
        self.min_gap = min_gap_seconds
        self._last_access: Dict[str, float] = {}   # domain → last access epoch time
        self._lock = threading.Lock()

    def wait(self, url: str) -> float:
        """
        Block until it is safe to access url's domain, then record the access.

        Returns the number of seconds waited (0 if no wait was needed).
        """
        domain = _domain(url)
        waited = 0.0

        with self._lock:
            last = self._last_access.get(domain, 0.0)
            now = time.time()
            elapsed = now - last
            if elapsed < self.min_gap:
                wait_time = self.min_gap - elapsed
                logger.debug(
                    f"Rate limiter: waiting {wait_time:.1f}s before {domain} "
                    f"(last access {elapsed:.0f}s ago)"
                )
                # Release lock while sleeping so other domains aren't blocked
                self._lock.release()
                try:
                    time.sleep(wait_time)
                    waited = wait_time
                finally:
                    self._lock.acquire()

            self._last_access[domain] = time.time()

        return waited

    def is_rate_limited(self, url: str) -> bool:
        """Non-blocking check — returns True if the domain was accessed too recently."""
        domain = _domain(url)
        with self._lock:
            last = self._last_access.get(domain, 0.0)
            return (time.time() - last) < self.min_gap

    def reset(self, url: str):
        """Remove a domain from the rate-limit tracking (e.g. after domain switch)."""
        domain = _domain(url)
        with self._lock:
            self._last_access.pop(domain, None)

    def clear(self):
        """Clear all rate-limit records (call between automation runs)."""
        with self._lock:
            self._last_access.clear()
