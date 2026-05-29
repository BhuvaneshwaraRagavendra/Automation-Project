# contact_page_helper/human_behavior.py
import time
import random
import logging
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver

logger = logging.getLogger(__name__)


class HumanBehavior:
    """
    Simulates human-like behavior and dismisses overlays that block form interaction.
    Cookie banners and popups are dismissed first so the form is fully accessible.
    """

    # Button text patterns to click for dismissing cookie/consent banners.
    # ⚠ Keep this list SPECIFIC to cookie consent — generic words like
    # "got it", "i understand", "continue", "close", "yes", "ok" also match
    # real contact-form instruction text and cause the driver to click the
    # wrong button, dismissing the form rather than the cookie banner.
    CONSENT_TEXTS = [
        "accept all", "accept cookies", "i accept", "i agree",
        "allow all", "allow cookies",
        "accept all cookies", "allow all cookies",
        "agree and continue", "agree to all",
    ]

    # CSS selectors for common consent banner frameworks
    CONSENT_SELECTORS = [
        # OneTrust
        "#onetrust-accept-btn-handler",
        "#accept-recommended-btn-handler",
        # Cookiebot
        "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "#CybotCookiebotDialogBodyButtonAccept",
        # Quantcast
        ".qc-cmp2-summary-buttons button:first-child",
        # Cookie Notice (WordPress plugin)
        "#cn-accept-cookie",
        ".cookie-notice-container .cn-set-cookie",
        # GDPR Cookie Consent (WordPress plugin)
        "#cookie_action_accept",
        # Complianz
        ".cmplz-accept",
        # WP AutoTerms
        ".wt-cli-accept-all-btn",
        # Generic patterns
        "[class*='cookie'][class*='accept']",
        "[class*='consent'][class*='accept']",
        "[id*='cookie'][id*='accept']",
        "[id*='consent'][id*='accept']",
        ".cc-accept", ".cc-btn.cc-allow",
        "[data-cc='accept-all']",
    ]

    def __init__(self, driver: WebDriver):
        self.driver = driver
        self.actions = ActionChains(driver)

    def perform(self):
        """
        1. Dismiss cookie/consent banners and popups
        2. Scroll to trigger lazy-loaders
        3. Brief focus cycle
        """
        self._dismiss_overlays()
        self._random_scroll()
        self._focus_blur_cycle()
        self._final_pause()

    # ----------------------------------------------------------

    def _dismiss_overlays(self):
        """
        Try to dismiss cookie consent banners and modal popups.
        Hard-bounded to 3s total so it never slows down form processing.
        """
        import threading
        deadline = [time.time() + 3.0]

        def timed_out():
            return time.time() > deadline[0]

        dismissed = self._try_consent_selectors(timed_out)
        if not dismissed and not timed_out():
            self._try_consent_by_text(timed_out)

        if not timed_out():
            self._close_popups()

    def _try_consent_selectors(self, timed_out=None) -> bool:
        """Try clicking known consent button selectors.
        Skips buttons that are inside a <form> element."""
        for selector in self.CONSENT_SELECTORS:
            if timed_out and timed_out():
                break
            try:
                buttons = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for btn in buttons:
                    if not (btn.is_displayed() and btn.is_enabled()):
                        continue
                    # Guard: skip if inside a form element
                    try:
                        if self.driver.execute_script(
                            "return arguments[0].closest('form') !== null;", btn
                        ):
                            continue
                    except Exception:
                        pass
                    self.driver.execute_script("arguments[0].click();", btn)
                    time.sleep(0.3)
                    logger.info(f"Dismissed consent banner via selector: {selector}")
                    return True
            except Exception:
                continue
        return False

    def _try_consent_by_text(self, timed_out=None) -> bool:
        """
        Find buttons whose visible text matches consent keywords.
        Only searches the first 20 buttons to stay fast.
        Uses CONSENT_TEXTS which are now specific to cookie/consent banners only.

        Guard: skip buttons that are inside a <form> element — those are contact
        form controls, not cookie consent buttons.
        """
        try:
            candidates = self.driver.find_elements(By.TAG_NAME, "button")[:20]
            for el in candidates:
                if timed_out and timed_out():
                    break
                try:
                    if not el.is_displayed():
                        continue
                    text = (el.text or "").strip().lower()
                    if not text:
                        continue

                    # Skip buttons that live inside a <form> — those are form controls,
                    # not cookie banners. This prevents clicking "Accept" or "Agree"
                    # buttons that are part of the contact form itself.
                    try:
                        inside_form = self.driver.execute_script(
                            "return arguments[0].closest('form') !== null;", el
                        )
                        if inside_form:
                            continue
                    except Exception:
                        pass

                    # Require full match or starts-with on specific consent phrases
                    if any(text == kw or text.startswith(kw) for kw in self.CONSENT_TEXTS):
                        self.driver.execute_script("arguments[0].click();", el)
                        time.sleep(0.3)
                        logger.info(f"Dismissed consent banner via text: '{el.text.strip()}'")
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    def _close_popups(self):
        """
        Close generic modal popups (X buttons, close icons).
        Only targets elements that are CLEARLY modal-close controls — not
        generic buttons that could be part of the contact form.
        """
        close_selectors = [
            # Aria-labelled close buttons (safe — only modals use these)
            "button[aria-label='Close']",
            "button[aria-label='close']",
            "button[aria-label='Dismiss']",
            # Plugin-specific close buttons
            ".modal-close", ".popup-close",
            ".fancybox-close", ".pum-close",
            # Cookie consent overlay close (when it's an X, not an accept button)
            ".cc-close", ".cookie-close",
        ]
        for selector in close_selectors:
            try:
                btns = self.driver.find_elements(By.CSS_SELECTOR, selector)
                for btn in btns:
                    if btn.is_displayed():
                        self.driver.execute_script("arguments[0].click();", btn)
                        time.sleep(0.2)
                        return
            except Exception:
                continue

    # ----------------------------------------------------------

    def _random_scroll(self):
        """Scroll to trigger lazy-loaders. Use 'instant' — smooth scrolling
        can trigger bot-detection heuristics on Cloudflare-protected sites."""
        try:
            scroll_height = self.driver.execute_script("return document.body.scrollHeight")
            mid = min(600, scroll_height // 2)
            # Scroll down to the middle of the page to reveal lazy-loaded content
            self.driver.execute_script(
                "window.scrollTo({top: arguments[0], behavior: 'instant'});", mid
            )
            time.sleep(0.15)
            # Scroll back up so the form at the top (if any) is in view
            self.driver.execute_script("window.scrollTo({top: 0, behavior: 'instant'});")
            time.sleep(0.1)
        except Exception:
            pass

    def _focus_blur_cycle(self):
        """Click body to ensure window focus."""
        try:
            self.driver.execute_script(
                "document.body.dispatchEvent(new MouseEvent('mousedown', {bubbles:true}));"
            )
            time.sleep(0.1)
            self.driver.execute_script(
                "document.body.dispatchEvent(new MouseEvent('mouseup', {bubbles:true}));"
            )
        except Exception:
            pass

    def _final_pause(self):
        """Brief pause before form filling begins."""
        time.sleep(0.1)
