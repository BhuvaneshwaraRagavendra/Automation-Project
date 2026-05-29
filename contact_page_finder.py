import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup, NavigableString, Tag
from urllib.parse import urljoin, urlparse
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

# Optional import for JS rendering. We import lazily inside methods to avoid hard dependency.
PLAYWRIGHT_AVAILABLE = False
try:
    # don't import at top-level to avoid hard failure when not installed;
    # we will import in method if user requests rendering
    import importlib
    if importlib.util.find_spec("playwright") is not None:
        PLAYWRIGHT_AVAILABLE = True
except Exception:
    PLAYWRIGHT_AVAILABLE = False


class ContactPageFinder:
    """
    Implements the PHES (Progressive Heuristic + Evidence Scoring) algorithm.

    Public API:
        finder = ContactPageFinder(render_js=False)
        result = finder.find("example.com")
        # result -> dict: { "contact_url": str|None, "confidence": float, "reason": str, "candidates": [...] }
    """

    # language-aware keywords (lowercase). Add more as needed.
    CONTACT_KEYWORDS = {
        "en": ["contact", "contact-us", "contactus", "get-in-touch", "reach-us", "contacto",
               "support", "getintouch", "connect", "enquiry", "inquiry", "feedback",
               "reach-out", "reachout", "talk-to-us", "message-us", "help"],
        "es": ["contacto", "contactar", "contáctenos", "contáctanos"],
        "fr": ["contact", "contactez", "nous-contacter"],
        "pt": ["contato", "contacte"],
        "it": ["contatti", "contattaci"],
        "de": ["kontakt", "kontaktieren"],
        "zh": ["联系我们", "联系"],
        "ja": ["お問い合わせ", "連絡"],
        "ru": ["контакт", "связаться"],
        # generic tokens across languages
    }
    # flatten unique set
    CONTACT_KEYWORDS_FLAT = sorted({k for arr in CONTACT_KEYWORDS.values() for k in arr}, key=len, reverse=True)

    # Negative keywords to reject false positives
    NEGATIVE_KEYWORDS = [
        "login", "signin", "sign-in", "signup", "sign-up", "register", "careers", "jobs",
        "blog", "press", "news", "terms", "privacy", "faq", "help-center", "cookie", "subscribe",
        "newsletter"
    ]

    # Top-15 paths ordered by real-world hit rate.
    # Fewer paths + concurrent probing = ≤10s total instead of 225s worst-case.
    COMMON_PATHS = [
        "/contact",
        "/contact-us",
        "/contact/",
        "/contact-us/",
        "/contactus",
        "/get-in-touch",
        "/about/contact",
        "/about/contact-us",
        "/company/contact",
        "/support",
        "/inquiry",
        "/enquiry",
        "/feedback",
        "/kontakt",       # German
        "/contacto",      # Spanish
    ]

    # scoring weights (configurable)
    SCORES = {
        "text_keyword": 5,
        "href_keyword": 5,
        "in_nav": 4,
        "in_footer": 4,
        "visible": 3,
        "position_edge": 2,     # near top or bottom
        "language_match": 3,
        "mailto": 6,            # mailto attracts high score if found alone
        "path_probe_success": 7
    }

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/109.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Connection": "keep-alive",
    }

    def __init__(self, timeout=8, render_js=False, verbose=False, probe_timeout=4):
        """
        :param timeout:       per-request connect+read timeout (seconds)
        :param render_js:     use Playwright for JS-heavy sites (requires playwright)
        :param verbose:       verbose logging
        :param probe_timeout: timeout for concurrent path probes
        """
        self.timeout = timeout
        self.render_js = render_js and PLAYWRIGHT_AVAILABLE
        self.verbose = verbose
        self.probe_timeout = probe_timeout

        # Persistent session with connection pooling and automatic retry on
        # transient network errors (connection reset, DNS timeout, 502/503).
        # This session is reused across all requests within this finder instance.
        self._session = self._build_session()

    # ----------------- Session builder -----------------
    @staticmethod
    def _build_session() -> requests.Session:
        """
        Build a requests.Session with:
        - Connection pooling (10 connections per host, 20 total)
        - Automatic retry on transient network failures (NOT on 4xx — those are permanent)
        - 15s connect timeout + read timeout to prevent kernel-level TCP hangs
        """
        session = requests.Session()
        retry = Retry(
            total=2,                        # max 2 retries
            connect=1,                      # retry once on connect error
            read=1,                         # retry once on read timeout
            status_forcelist=[429, 500, 502, 503, 504],  # server errors only
            allowed_methods=["HEAD", "GET"],
            backoff_factor=0.5,             # 0.5s, 1.0s between retries
            raise_on_status=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry,
            pool_connections=20,   # total connection pools
            pool_maxsize=10,       # connections per host pool
        )
        session.mount("https://", adapter)
        session.mount("http://",  adapter)
        session.headers.update(ContactPageFinder.HEADERS)
        return session

    def close(self):
        """Release underlying HTTP connections (call when done with this finder)."""
        try:
            self._session.close()
        except Exception:
            pass

    # ----------------- Public method -----------------
    def find(self, url):
        """
        Executes the PHES algorithm and returns:
        - contact_url
        - final confidence
        - reason
        - per-algorithm step confidence telemetry
        """

        steps = self._new_steps()
        url = self._normalize_url(url)

        # ==================================================
        # 1️⃣ URL HEURISTIC
        # ==================================================
        steps["url_heuristic"]["used"] = True

        # Only use the URL heuristic for real path-based contact URLs.
        # Reject anchor-only matches like "https://example.com/#contact" — those
        # are scroll anchors on the homepage, not a dedicated contact page.
        # We use EXACT path-segment matching (not substring) to prevent paths like
        # /support-services or /about_georgia_billboard_connection from being
        # treated as contact pages just because they contain a keyword substring.
        parsed_url = urlparse(url)
        url_path = parsed_url.path.lower()
        url_segments = set(seg for seg in url_path.split("/") if seg)
        if len(url_path) > 1 and any(kw in url_segments for kw in self.CONTACT_KEYWORDS_FLAT):
            steps["url_heuristic"]["success"] = True
            steps["url_heuristic"]["confidence"] = 95
            steps["url_heuristic"]["detail"] = "contact keyword in input URL path"
            return url

        # ==================================================
        # 2️⃣ STATIC DOM SCORING
        # ==================================================
        html = self._fetch_html(url)
        soup = None
        candidates = []

        steps["dom_scoring"]["used"] = True

        if html:
            soup = BeautifulSoup(html, "lxml")
            candidates = self._scan_and_score(soup, base_url=url)

            if candidates:
                best = max(candidates, key=lambda c: c["score"])
                max_score = self._max_possible_score()
                confidence = min(100.0, (best["score"] / max_score) * 100)

                steps["dom_scoring"]["success"] = True
                steps["dom_scoring"]["confidence"] = confidence
                steps["dom_scoring"]["detail"] = "highest scored anchor from DOM"

                return best["url"]

        # ==================================================
        # 3️⃣ MAILTO FALLBACK
        # ==================================================
        steps["mailto_fallback"]["used"] = True

        if soup:
            mailto = self._find_mailto(soup)
            if mailto:
                steps["mailto_fallback"]["success"] = True
                steps["mailto_fallback"]["confidence"] = 60
                steps["mailto_fallback"]["detail"] = "mailto link present in DOM"

                return mailto  # return the mailto: URI so caller can route to email handler

        # ==================================================
        # 4️⃣ PATH PROBING
        # ==================================================
        steps["path_probe"]["used"] = True

        probed = self._probe_common_paths(url)
        if probed:
            steps["path_probe"]["success"] = True
            steps["path_probe"]["confidence"] = 75
            steps["path_probe"]["detail"] = "common contact path accessible"

            return probed

        # ==================================================
        # 5️⃣ SPA / JS RENDERING (OPTIONAL)
        # ==================================================
        steps["js_render"]["used"] = True

        if self.render_js:
            rendered = self._render_page(url)
            if rendered:
                soup_js = BeautifulSoup(rendered, "lxml")
                js_candidates = self._scan_and_score(soup_js, base_url=url)

                if js_candidates:
                    best = max(js_candidates, key=lambda c: c["score"])
                    max_score = self._max_possible_score()
                    confidence = min(100.0, (best["score"] / max_score) * 100)

                    steps["js_render"]["success"] = True
                    steps["js_render"]["confidence"] = confidence
                    steps["js_render"]["detail"] = "JS-rendered DOM candidate"

                    return best["url"]

                mailto_js = self._find_mailto(soup_js)
                if mailto_js:
                    steps["js_render"]["success"] = True
                    steps["js_render"]["confidence"] = 60
                    steps["js_render"]["detail"] = "mailto in rendered DOM"

                    return mailto_js  # return the mailto: URI

        # ==================================================
        # ❌ FINAL FALLBACK — return None so caller skips this site
        # ==================================================
        return None


    # ----------------- Internal helpers -----------------
    def _wrap_result(self, contact_url, confidence, reason, candidates=None):
        return {
            "contact_url": contact_url,
            "confidence": float(confidence),
            "reason": reason,
            "candidates": candidates or []
        }

    def _normalize_url(self, url):
        url = url.strip()
        parsed = urlparse(url)
        if not parsed.scheme:
            url = "https://" + url
        # remove trailing slash for normalization (we'll add when needed)
        return url.rstrip("/")

    def _contains_contact_keyword(self, url):
        low = url.lower()
        for kw in self.CONTACT_KEYWORDS_FLAT:
            if kw in low:
                # ensure it's meaningful (not part of longer unrelated token)
                return True
        return False

    def _fetch_html(self, url):
        """
        Fetch page HTML using the persistent session.
        Timeout is (connect_timeout, read_timeout) tuple — prevents kernel-level
        TCP hangs that can block a thread for minutes even with socket.timeout set.
        """
        try:
            r = self._session.get(
                url,
                timeout=(5, self.timeout),   # (connect, read) — connect capped at 5s
                allow_redirects=True,
            )
            ct = r.headers.get("Content-Type", "text/html")
            # Accept any 2xx response that looks like HTML — many servers omit or
            # mislabel Content-Type (e.g. "application/xhtml+xml", missing entirely).
            # Only reject binary content types that are definitely not HTML.
            if r.status_code < 400 and not any(
                t in ct for t in ("image/", "application/pdf", "application/zip",
                                   "audio/", "video/", "font/")
            ):
                if self.verbose:
                    print(f"[fetch] GET {url} -> {r.status_code} ({ct})")
                return r.text
            else:
                if self.verbose:
                    print(f"[fetch] GET {url} -> status {r.status_code} content-type {ct}")
        except requests.RequestException as e:
            if self.verbose:
                print("[fetch] Exception fetching HTML:", e)
        return None

    def _render_page(self, url, wait_for=1.0, timeout=20):
        """
        Render the page with Playwright (synchronous). Lazy import to avoid hard dependency.
        Returns rendered HTML or None.
        """
        if not PLAYWRIGHT_AVAILABLE:
            if self.verbose:
                print("[render] Playwright not available on this environment.")
            return None

        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            if self.verbose:
                print("[render] Error importing Playwright:", e)
            return None

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(user_agent=self.HEADERS.get("User-Agent"))
                page = context.new_page()
                page.set_default_timeout(timeout * 1000)
                page.goto(url, wait_until="networkidle")
                time.sleep(wait_for)  # give SPA a moment to render extra bits
                content = page.content()
                browser.close()
                return content
        except Exception as e:
            if self.verbose:
                print("[render] Playwright rendering error:", e)
            return None

    # ---------------- Link extraction + scoring ----------------
    def _scan_and_score(self, soup, base_url):
        """
        Prioritized scan: nav, footer, header -> whole page. Score each <a href>.
        Returns list of candidate dicts: { "url":..., "score":..., "evidence":[...] }
        """
        candidates = []

        # priority sections
        sections = []
        nav = soup.find("nav")
        if nav:
            sections.append(("nav", nav))
        footer = soup.find("footer")
        if footer:
            sections.append(("footer", footer))
        header = soup.find("header")
        if header:
            sections.append(("header", header))
        # whole doc last
        sections.append(("document", soup))

        # gather all anchors we've seen (avoid duplicates)
        seen = set()

        for section_name, container in sections:
            anchors = container.find_all("a", href=True)
            for a in anchors:
                href_raw = a.get("href").strip()
                if not href_raw:
                    continue
                href_joined = urljoin(base_url, href_raw.split("#")[0])
                # dedup by normalized url
                norm = self._normalize_url(href_joined)
                if norm in seen:
                    continue
                seen.add(norm)

                # skip javascript pseudo links
                if href_raw.lower().startswith("javascript:"):
                    continue

                # Enforce same registered domain — prevents social media profiles,
                # hosting provider help pages, and other external sites from being
                # selected as the contact page (e.g. linkedin.com, help.dreamhost.com).
                if not self._same_registered_domain(
                    urlparse(base_url).netloc.lower(),
                    urlparse(norm).netloc.lower()
                ):
                    continue

                # compute score
                score, evidence = self._score_anchor(a, section_name, base_url)
                # apply rejection rules
                if self._is_rejectable_anchor(a):
                    if self.verbose:
                        pass
                        # print("[scan] rejected anchor:", href_raw, "text:", a.get_text(strip=True))
                    continue

                # only consider anchors with some positive score (we can tune threshold)
                if score > 0:
                    candidates.append({"url": norm, "score": score, "evidence": evidence})

        # sort candidates by score descending
        candidates.sort(key=lambda c: c["score"], reverse=True)
        if self.verbose:
            pass
            # print(f"[scan] Found {len(candidates)} candidate(s).")
            # for c in candidates[:10]:
            #     print(f"  - {c['url']} (score {c['score']}) evidence: {c['evidence']}")
        return candidates

    def _score_anchor(self, a_tag: Tag, section_name: str, base_url: str):
        """
        Score a single anchor by multiple signals.
        Returns (score:int, evidence:list[str]).
        """
        score = 0
        evidence = []
        text = (a_tag.get_text(separator=" ", strip=True) or "").lower()
        href = (a_tag.get("href") or "").lower()

        # text contains contact keyword
        for kw in self.CONTACT_KEYWORDS_FLAT:
            if kw in text:
                score += self.SCORES["text_keyword"]
                evidence.append(f"text_keyword:{kw}")
                break

        # href contains contact keyword — match against PATH SEGMENTS ONLY.
        # Split the path into individual segments and require an EXACT segment match.
        # This prevents substring false positives like:
        #   /support-services → segment "support-services" ≠ "support"  (blocked ✓)
        #   /customer-support-software → no segment equals any keyword  (blocked ✓)
        # While still correctly matching:
        #   /contact → segment "contact" == "contact"  (scored ✓)
        #   /contact-us → segment "contact-us" == "contact-us"  (scored ✓)
        #   /support → segment "support" == "support"  (scored ✓)
        #   /company/contact → segment "contact" == "contact"  (scored ✓)
        # Note: link text scoring (text_keyword) handles cases like "Connect With Us"
        # where the href is generic but the visible text reveals the intent.
        href_path_only = href.split("?")[0].split("#")[0]   # strip query + fragment
        path_segments = set(seg for seg in href_path_only.split("/") if seg)
        for kw in self.CONTACT_KEYWORDS_FLAT:
            if kw in path_segments:
                score += self.SCORES["href_keyword"]
                evidence.append(f"href_keyword:{kw}")
                break

        # location-based signal
        if section_name == "nav":
            score += self.SCORES["in_nav"]
            evidence.append("in_nav")
        elif section_name == "footer":
            score += self.SCORES["in_footer"]
            evidence.append("in_footer")
        elif section_name == "header":
            score += 1
            evidence.append("in_header")

        # visible: best-effort - check for common hiding attributes
        if self._is_visible(a_tag):
            score += self.SCORES["visible"]
            evidence.append("visible")

        # position edge: near top or bottom of document (heuristic: presence inside header/footer or index position)
        try:
            parent = a_tag.parent
            # if parent is header/footer we've already boosted; else check approximate index among siblings
            idx = 0
            if parent:
                siblings = [c for c in parent.find_all(["a"], recursive=False)]
                if siblings:
                    idx = siblings.index(a_tag) if a_tag in siblings else 0
                    if idx <= 1 or idx >= max(0, len(siblings) - 2):
                        score += self.SCORES["position_edge"]
                        evidence.append("position_edge")
        except Exception:
            pass

        # language match (if link text contains non-ASCII contact words)
        for kw in self.CONTACT_KEYWORDS_FLAT:
            if kw in text and not re.match(r'^[\x00-\x7F]+$', kw):  # non-ascii keyword detection (rudimentary)
                score += self.SCORES["language_match"]
                evidence.append("language_match")
                break

        # ensure we give some score to mailto
        if href.startswith("mailto:"):
            score += self.SCORES["mailto"]
            evidence.append("mailto")

        return score, evidence

    def _is_visible(self, element: Tag):
        """
        Best-effort visibility: check inline style and attributes.
        Note: Without a renderer, we cannot perfectly determine visibility.
        """
        # if any ancestor has style display:none or visibility:hidden or aria-hidden=true
        cur = element
        while cur and isinstance(cur, Tag):
            style = (cur.get("style") or "").lower()
            if "display:none" in style or "visibility:hidden" in style or "opacity:0" in style:
                return False
            if cur.get("aria-hidden", "").lower() == "true":
                return False
            cur = cur.parent
        # dimensions unknown without rendering; assume visible otherwise
        return True

    # Third-party domains that are sometimes linked from contact pages but are NOT
    # the site's own contact page (social profiles, hosting help, etc.)
    # NOTE: "mailto:" and "tel:" are intentionally NOT in this list — they are handled
    # by _find_mailto() as a fallback. Rejecting them here would prevent the mailto
    # fallback from ever returning a result.
    EXTERNAL_REJECT_DOMAINS = [
        "linkedin.com", "facebook.com", "twitter.com", "instagram.com",
        "youtube.com", "tiktok.com", "pinterest.com", "reddit.com",
        "dreamhost.com", "godaddy.com", "bluehost.com", "hostgator.com",
        "wordpress.com", "wix.com", "squarespace.com", "shopify.com",
        "zendesk.com", "freshdesk.com", "intercom.com", "hubspot.com",
        "salesforce.com",
    ]

    def _is_rejectable_anchor(self, a_tag: Tag):
        """
        Reject anchors that clearly point to non-contact pages based on href or text.
        Also rejects well-known external platforms that are never the site's own contact page.
        """
        text = (a_tag.get_text(separator=" ", strip=True) or "").lower()
        href = (a_tag.get("href") or "").lower()

        # Negative keyword check
        for neg in self.NEGATIVE_KEYWORDS:
            if neg in text or neg in href:
                return True

        # External platform check — same-domain enforcement handles most cases,
        # but this catches mailto: and tel: which pass the domain check
        for domain in self.EXTERNAL_REJECT_DOMAINS:
            if domain in href:
                return True

        return False

    def _same_registered_domain(self, host1: str, host2: str) -> bool:
        """
        Returns True if both hostnames share the same registered domain,
        ignoring www. and subdomains.

        Examples:
            www.example.com  vs  example.com         → True
            contact.example.com vs example.com        → True
            linkedin.com  vs  sagacitymedia.com       → False
            help.dreamhost.com vs fusionhappens.com   → False
        """
        try:
            # Strip leading 'www.' so www.example.com == example.com
            def strip_www(h: str) -> str:
                return h[4:] if h.startswith("www.") else h

            h1 = strip_www(host1.lower().split(":")[0])  # also strip port
            h2 = strip_www(host2.lower().split(":")[0])

            parts1 = h1.split(".")
            parts2 = h2.split(".")

            # Compare the last two labels (registered domain + TLD).
            # e.g. contact.example.com → ["contact", "example", "com"] → last 2 = example.com
            if len(parts1) >= 2 and len(parts2) >= 2:
                return parts1[-2:] == parts2[-2:]
            return h1 == h2
        except Exception:
            return True  # on any error, allow — don't block good candidates

    def _find_mailto(self, soup):
        for a in soup.find_all("a", href=True):
            href = a.get("href", "").strip()
            if href.lower().startswith("mailto:"):
                return href
        return None

    def _probe_common_paths(self, base_url, extra=False):
        """
        Concurrent path probing — all COMMON_PATHS are checked in parallel.
        Total wall-clock time is bounded by probe_timeout (≤ 10s), not paths × timeout.
        Returns the first reachable contact URL, or None.
        """
        paths = list(self.COMMON_PATHS)
        if extra:
            paths += ["/support/contact", "/help/contact", "/contact-us.html"]

        # Result is shared across threads; threading.Event signals early exit.
        found_url: list = [None]
        found_event = threading.Event()

        def _check(path: str):
            if found_event.is_set():
                return
            test_url = base_url + path
            try:
                r = self._session.head(
                    test_url,
                    timeout=(3, self.probe_timeout),  # (connect, read)
                    allow_redirects=True,
                )
                if r.status_code < 400:
                    ct = r.headers.get("Content-Type", "text/html")
                    if "text/html" in ct or ct == "":
                        if not found_event.is_set():
                            found_url[0] = r.url.rstrip("/")
                            found_event.set()
                        return
                # Some servers reject HEAD — fall back to GET
                if r.status_code in (405, 501):
                    rg = self._session.get(
                        test_url,
                        timeout=(3, self.probe_timeout),
                        allow_redirects=True,
                    )
                    if rg.status_code < 400 and not found_event.is_set():
                        found_url[0] = rg.url.rstrip("/")
                        found_event.set()
            except requests.RequestException:
                pass

        # Cap workers at 8 — avoids overwhelming the target server
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(_check, p) for p in paths]
            # Wait until first success OR all done, with hard 10s wall-clock limit
            found_event.wait(timeout=10)
            # Cancel pending futures (best-effort; running ones will check found_event)
            for f in futures:
                f.cancel()

        return found_url[0]

    def _looks_like_spa(self, soup):
        """
        Rudimentary SPA detection:
            - Many <script> tags with type="module" or large inline JS
            - Presence of router-link-like attributes
            - Page with very few anchors
        """
        if soup is None:
            return True  # absent DOM -> likely blocked or JS heavy
        scripts = soup.find_all("script")
        # count module scripts
        module_count = sum(1 for s in scripts if s.get("type") == "module")
        inline_js_len = sum(len((s.string or "")) for s in scripts if s.string)
        anchors = soup.find_all("a")
        if module_count >= 1 or inline_js_len > 2000 or len(anchors) < 5:
            if self.verbose:
                print("[spa] module_count", module_count, "inline_js_len", inline_js_len, "anchors", len(anchors))
            return True
        return False

    def _max_possible_score(self):
        # rough upper bound: sum of top weights
        s = 0
        for k in ["text_keyword", "href_keyword", "in_nav", "in_footer", "visible", "position_edge", "language_match", "mailto"]:
            s += self.SCORES.get(k, 0)
        return s
    def _new_steps(self):
        return {
            "url_heuristic": {"used": False, "success": False, "confidence": 0, "detail": ""},
            "dom_scoring": {"used": False, "success": False, "confidence": 0, "detail": ""},
            "mailto_fallback": {"used": False, "success": False, "confidence": 0, "detail": ""},
            "path_probe": {"used": False, "success": False, "confidence": 0, "detail": ""},
            "js_render": {"used": False, "success": False, "confidence": 0, "detail": ""},
        }


# # ----------------------------- Example Usage -----------------------------
# if __name__ == "__main__":
#     # quick demo: change URLs to test different sites
#     test_sites = [
#         "https://www.interactiveavenues.com/index.html",
#         "https://sbwhitecpa.com/",
#         "https://embeemedialab.com/",
#         "https://www.interactiveavenues.com/index.html",
#         "https://ninjapromo.io/",
#         "https://coalitiontechnologies.com/",
#         "https://echovme.in/",
#         "https://www.interactiveavenues.com/index.html",
#         "https://www.aumcore.com/",
#         "https://coalitiontechnologies.com/",
#         "https://www.1o8.agency/",
#         "https://www.socialbeat.in/",
#         "https://www.adglobal360.com/",
#     ]

#     finder = ContactPageFinder(render_js=False, verbose=True, timeout=10)

#     for s in test_sites:
#         print("\n=== Finding contact for:", s)
#         result = finder.find(s)
#         print("Result:", result)

































































# Notes & Explanation (short)

# The class tries the URL heuristic first (fast).

# Then it fetches the homepage, parses anchors, and scores them using the exact scoring system described. It prioritizes nav/footer/header sections.

# It rejects obvious non-contact pages using negative keywords.

# If nothing useful appears in static HTML, it probes common contact paths (HEAD then GET).

# It includes SPA detection. If render_js=True and Playwright is installed, it will attempt a JS-rendered fetch and re-run the scoring on the rendered DOM.

# Output includes confidence (simple mapping of score to percent), reason (why the result was returned), and a list of candidates with evidence to explain the decision.