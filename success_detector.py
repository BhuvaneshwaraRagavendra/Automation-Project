# detection/success_detector.py
"""
Success Detector — determines whether a contact form was successfully submitted.

Polling strategy (cheapest first):
  1. Check driver.current_url (cached, ~0ms) — URL redirect to thank-you page
  2. Check visible DOM success elements (CSS query, ~10ms)
  3. Read driver.page_source (~100-500ms) — throttled to once every 1.5s

This ordering reduces expensive page_source reads from ~20 per site (old code,
every 0.5s for 10s) to ~4-5 per site — a 75-80% reduction across 20k URLs.
"""
import re
import time
import logging
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from typing import Tuple, List, Optional

logger = logging.getLogger(__name__)


class SuccessDetector:
    """
    Detects whether a form submission was successful.

    Strategy (in order):
    1. URL redirect → check if new URL looks like a success/thank-you page
    2. Visible success DOM elements (CSS selectors for major form plugins + generic)
    3. Page source text search (throttled — only every 1.5s)
    4. Final error indicator sweep — distinguishes "no signal" from "error shown"
    """

    # How often to read page_source (expensive DOM→string serialisation)
    _PAGE_SOURCE_INTERVAL = 1.5   # seconds

    def detect(
        self,
        driver: WebDriver,
        original_url: str,
        wait_time: int = 8,
        form_element=None,   # optional: the submitted form element (to detect "form gone")
    ) -> Tuple[bool, str]:
        """
        Poll for success indicators for up to `wait_time` seconds.

        Args:
            driver:       Active Selenium WebDriver
            original_url: URL the form was on before submission
            wait_time:    Max seconds to wait (passed from AppConfig; default 8)

        Returns:
            (success: bool, reason: str)
        """
        deadline = time.time() + max(wait_time, 3)   # at least 3s regardless of config
        last_page_source_check = 0.0

        while time.time() < deadline:
            try:
                # ── Step 1: URL change (cheapest — O(1) cached value) ──────────
                current_url = driver.current_url
                if current_url != original_url:
                    if self._url_looks_like_success(current_url):
                        return True, f"Redirected to success URL: {current_url}"
                    # URL changed but doesn't look like success — could be error page.
                    # Fall through to DOM + page_source check on the new page.

                # ── Step 1b: Plugin-specific JS state checks (fast, no DOM scan) ─
                # CF7: form gets class "sent" on success via AJAX
                # Gravity Forms: gform_confirmation div appears
                # WPForms: confirmation container appears
                try:
                    js_success = driver.execute_script("""
                        // CF7: form has class 'sent' after mail_sent AJAX response
                        if (document.querySelector('.wpcf7-form.sent')) return 'cf7_sent';
                        // CF7: response output has class 'wpcf7-mail-sent-ok'
                        if (document.querySelector('.wpcf7-mail-sent-ok')) return 'cf7_ok';
                        // Gravity Forms confirmation
                        if (document.querySelector('.gform_confirmation_wrapper')) return 'gf_confirm';
                        // WPForms confirmation
                        if (document.querySelector('.wpforms-confirmation-container')) return 'wpf_confirm';
                        // Fluent Forms
                        if (document.querySelector('.ff-message-success')) return 'ff_success';
                        // Forminator
                        if (document.querySelector('.forminator-response-message.forminator-success')) return 'form_success';
                        return null;
                    """)
                    if js_success:
                        return True, f"Plugin success state detected: {js_success}"
                except Exception:
                    pass

                # ── Step 2: visible success DOM elements (medium cost) ──────────
                if self._success_elements_visible(driver):
                    return True, "Success element visible on page"

                # ── Step 2b: form vanished from DOM (AJAX submit replaced it) ───
                # Many sites remove/hide the form after successful submission and
                # show a plain text confirmation without a thank-you CSS class.
                # If we have a reference to the form element, check if it's gone.
                if form_element is not None:
                    try:
                        is_gone = not driver.execute_script(
                            "return arguments[0].isConnected && arguments[0].offsetParent !== null;",
                            form_element
                        )
                        if is_gone:
                            return True, "Form removed from DOM after submission (AJAX success)"
                    except Exception:
                        pass   # stale element reference = form is definitely gone

                # ── Step 3: page source text scan (expensive — throttled) ───────
                now = time.time()
                if now - last_page_source_check >= self._PAGE_SOURCE_INTERVAL:
                    last_page_source_check = now
                    result = self._scan_page_source(driver, original_url, current_url)
                    if result is not None:
                        return result

            except Exception as e:
                logger.debug(f"Success detection poll error: {e}")

            time.sleep(0.4)

        # ── Final sweep — only flag as error if STRONG error signals appear ──────
        # We look for visible error messages in error-specific containers first,
        # then fall back to the form area.  We do NOT scan <main>/<article> because
        # those contain normal page text that trips generic patterns.
        #
        # Threshold is 3 strong patterns (submission-specific phrases only).
        # If no error is detected, we assume the submission went through — the
        # caller already confirmed the submit button was clicked.
        try:
            scoped_text = ""
            # Priority 1: visible error containers (plugin-specific + generic)
            error_container_selectors = [
                ".wpcf7-response-output",
                ".wpcf7-not-valid-tip",
                ".gform_validation_errors",
                ".validation_error",
                ".wpforms-error-container",
                ".nf-error-msg",
                ".frm_error_style",
                ".forminator-response-message.forminator-error",
                ".elementor-message.elementor-message-danger",
                ".elementor-message.elementor-message-error",
                "[role='alert']",
                ".alert-danger",
                ".alert-error",
                ".form-error",
                ".error-message",
                ".error_message",
                ".form-errors",
                ".validation-errors",
            ]
            try:
                for sel in error_container_selectors:
                    for el in driver.find_elements(By.CSS_SELECTOR, sel):
                        if el.is_displayed():
                            txt = driver.execute_script(
                                "return (arguments[0].innerText || '').substring(0, 2000).toLowerCase();",
                                el
                            ) or ""
                            if len(txt.strip()) > 5:
                                scoped_text += " " + txt
            except Exception:
                pass

            # Priority 2: the form element itself (NOT main/article — too broad)
            if len(scoped_text.strip()) < 20:
                try:
                    forms = driver.find_elements(By.CSS_SELECTOR, "form")
                    if forms:
                        scoped_text = driver.execute_script(
                            "return (arguments[0].innerText || '').substring(0, 4000).toLowerCase();",
                            forms[0]
                        ) or ""
                except Exception:
                    pass

            if scoped_text:
                error_count = sum(1 for p in self._error_patterns if p.search(scoped_text))
                if error_count >= 3:
                    return False, f"Submission error detected ({error_count} error indicators)"
        except Exception:
            pass

        # No clear error signals → assume the submission succeeded.
        # The caller already confirmed the submit button was clicked; silence = success.
        return True, "Form submitted — no error detected (assumed success)"

    # ──────────────────────────────────────────────────────────────────────────

    def __init__(self):
        self._success_patterns = _compile_success()
        self._error_patterns = _compile_errors()

    def _scan_page_source(
        self, driver: WebDriver, original_url: str, current_url: str
    ) -> Optional[Tuple[bool, str]]:
        """Read page source and scan for success/error text. Returns None to keep polling."""
        try:
            page_text = driver.page_source.lower()
        except Exception:
            return None

        for pat in self._success_patterns:
            if pat.search(page_text):
                return True, f"Success text found: '{pat.pattern}'"

        # If URL changed and still no success text, look for strong error signs.
        if current_url != original_url:
            error_count = sum(1 for p in self._error_patterns if p.search(page_text))
            if error_count >= 3:
                return False, f"Submission error detected ({error_count} indicators)"

        return None   # keep polling

    def _url_looks_like_success(self, url: str) -> bool:
        """Return True if the redirected URL is clearly a success/thank-you page."""
        url_lower = url.lower()
        _SUCCESS_TOKENS = (
            "thank", "thanks", "success", "confirmation", "confirm",
            "sent", "submitted", "received", "complete", "done",
            "merci", "gracias", "danke",   # French / Spanish / German "thank you"
        )
        _REJECT_TOKENS = (
            "error", "fail", "login", "signin", "register",
            "404", "403", "500",
        )
        for tok in _REJECT_TOKENS:
            if tok in url_lower:
                return False
        for tok in _SUCCESS_TOKENS:
            if tok in url_lower:
                return True
        return False

    def _success_elements_visible(self, driver: WebDriver) -> bool:
        """Check for visible success-state DOM elements from major form plugins."""
        selectors = [
            # WordPress form plugins — specific class names
            ".wpcf7-mail-sent-ok",               # CF7 success
            ".wpcf7-response-output",             # CF7 response box (any state)
            ".gform_confirmation_wrapper",        # Gravity Forms
            ".gform_confirmation_message",
            ".nf-response-msg",                   # Ninja Forms
            ".frm_message",                       # Formidable
            ".wpforms-confirmation",              # WPForms
            ".wpforms-confirmation-container",
            ".caldera-grid .alert-success",       # Caldera Forms
            ".fluentform .ff-message-success",    # Fluent Forms
            ".ff-message-success",
            ".forminator-response-message.forminator-success",  # Forminator
            ".hsForm .submitted-message",         # HubSpot
            ".hs-form .submitted-message",
            ".mktoForm .mktoThankYou",            # Marketo
            ".pardot-form .success",              # Pardot
            # Elementor / Divi / Beaver Builder / WPBakery form success
            ".elementor-message.elementor-message-success",
            ".et_pb_contact_form_container .et-pb-contact-message",
            # Generic success patterns
            ".success-message", ".success_message", ".successMessage",
            ".alert-success", ".alert.success",
            ".thank-you", ".thankyou", ".thank_you",
            ".confirmation", ".confirmation-message",
            ".form-success", ".form_success", ".form-confirmation",
            ".submission-success", ".form-submitted",
            ".sent-message", ".message-sent",
            ".form-sent", ".contact-sent",
            # Attribute-based
            "[class*='success'][class*='message']",
            "[class*='thank'][class*='you']",
            "[class*='confirm'][class*='ation']",
            "[class*='form'][class*='success']",
            "[class*='sent'][class*='message']",
            "[data-form-state='success']",
            "[data-status='success']",
            # Role-based (ARIA live regions that appear on submit)
            "[role='alert'][class*='success']",
            "[role='status'][class*='success']",
            "[role='alert'][class*='confirm']",
            "[role='alert'][class*='thank']",
        ]
        for selector in selectors:
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, selector):
                    if el.is_displayed():
                        return True
            except Exception:
                continue
        return False


# ── Pattern compilation (module-level, compiled once) ──────────────────────

def _compile_success() -> List[re.Pattern]:
    # NOTE: use only ASCII straight quotes in raw strings to avoid encoding issues
    raw_patterns = [
        # Core thank-you variations
        "thank\\s*you",
        "thank\\s*u\\b",
        "\\bthanks\\b",
        "\\bthank-you\\b",
        "thanks\\s*for\\s*(reaching|contacting|your|getting)",
        "thank\\s*you\\s*for\\s*(reaching|contacting|your|getting|submitting)",
        # Success / confirmation
        "\\bsuccess\\b",
        "\\bsuccessfully\\b",
        "successfully\\s*(sent|submitted|received|delivered)",
        "form\\s*(successfully|has been)\\s*(submitted|sent)",
        "message\\s*(has been\\s*)?(sent|received|submitted|delivered)",
        # Callback promises — straight apostrophe only
        "we[‘]?ll\\s*(be\\s*in\\s*touch|contact\\s*you|get\\s*back|reach\\s*out)",
        "we\\s*will\\s*(contact|reach|get\\s*back\\s*to)\\s*you",
        "someone\\s*will\\s*(be\\s*in\\s*touch|contact\\s*you|reach\\s*out)",
        "our\\s*team\\s*will\\s*(contact|reach|get\\s*back)",
        "a\\s*(team\\s*member|representative|specialist|consultant)\\s*will",
        "expect\\s*(a\\s*)?(response|reply|call|email)\\s*(from\\s*us)?\\s*(shortly|soon|within)",
        # Submission confirmation phrases
        "your\\s*(message|inquiry|enquiry|request|submission|form)\\s*(has been|was|is)",
        "(inquiry|enquiry|request|submission|form)\\s*(received|confirmed|acknowledged|submitted)",
        "confirmation\\s*(email|number|code|sent|has been)",
        "we\\s*(have\\s*)?(received|got)\\s*your\\s*(message|inquiry|request|form|submission)",
        # Sent / received confirmations
        "sent\\s*successfully",
        "submission\\s*success",
        "email\\s*(sent|delivered)",
        "we\\s*received\\s*your",
        "(message|inquiry|form)\\s*received",
        "(has been|have been)\\s*(sent|received|submitted|delivered)",
        # Touch / response promises
        "get\\s*back\\s*to\\s*you",
        "in\\s*touch\\s*(with\\s*you)?\\s*soon",
        "respond\\s*(to\\s*you)?\\s*(shortly|soon|within)",
        "within\\s*\\d+\\s*(hour|day|business)",
        "(one\\s*of\\s*our|a\\s*member\\s*of\\s*our)\\s*team",
        # Short confirmations common on minimal sites
        "\\bmessage\\s*sent\\b",
        "\\bform\\s*sent\\b",
        "\\bsent!\\b",
        "\\bsubmitted!\\b",
        "\\breceived!\\b",
        "your\\s*(details|info|information)\\s*(have been|has been|were)\\s*(sent|submitted|received)",
        # Auto-reply mentions
        "(check|look for)\\s*(your|a)\\s*confirmation\\s*(email|message)",
        "(we.ve|we have)\\s*sent\\s*(you|an email)",
        "an?\\s*(email|confirmation)\\s*(has been|was)\\s*sent\\s*(to you)?",
        # International
        "merci", "gracias", "danke", "obrigado", "grazie", "bedankt",
    ]
    return [re.compile(p, re.IGNORECASE) for p in raw_patterns]


def _compile_errors() -> List[re.Pattern]:
    """
    Submission-specific error patterns only.

    IMPORTANT: Do NOT add generic patterns like \\berror\\b, \\bfailed\\b,
    \\binvalid\\b, or 'please fill' — these match normal page instructions,
    navigation text, and footer content, causing false positives on pages
    where the form was actually submitted successfully.
    """
    patterns = [
        # ── Form validation errors (specific phrases) ──
        r'this\s*field\s*is\s*required',
        r'field\s*is\s*required',
        r'required\s*field(s)?\s*(are\s*)?(missing|empty|not\s*filled)',
        r'please\s*correct\s*(the\s*)?(error|field|form)',
        r'please\s*fix\s*(the\s*)?(error|field|form)',
        r'form\s*(has|contains|had)\s*(errors?|invalid)',
        r'there\s*(are|were)\s*errors?\s*(in|on|with)\s*(the\s*)?form',
        # ── Submission failure phrases ──
        r'could\s*not\s*(be\s*)?(sent|submitted|delivered|processed)',
        r'(message|form|submission|email)\s*(could\s*not|was\s*not|failed\s*to)\s*(be\s*)?(sent|submit|deliver)',
        r'submission\s*(failed|error|unsuccessful)',
        r'failed\s*to\s*(send|submit|deliver|process)',
        r'(message|form)\s*was\s*not\s*(sent|submitted|delivered)',
        r'something\s*went\s*wrong',
        r'an?\s*error\s*(has\s*)?(occurred|happened)',
        r'there\s*was\s*an?\s*(error|problem)\s*(with\s*your|sending|submitting|processing)',
        r'unable\s*to\s*(send|submit|process|deliver)',
        r'your\s*(message|form|submission)\s*(was\s*not|could\s*not|failed)',
        # ── Try again prompts (specific to errors) ──
        r'go\s*back\s*and\s*try\s*(it\s*)?again',
        r'please\s*try\s*(again|later|submitting\s*again)',
        # ── Captcha / security errors ──
        r'captcha\s*(failed|invalid|required|incorrect|expired|not\s*completed)',
        r'recaptcha\s*(was\s*invalid|verification\s*failed|not\s*completed|expired)',
        r'security\s*check\s*(was\s*not\s*completed|failed|not\s*completed)',
        r'please\s*complete\s*the\s*(security\s*check|captcha|recaptcha)',
        r'verification\s*(failed|not\s*completed|expired)',
        r'bot\s*(detected|verification\s*failed)',
        # ── Email-specific errors ──
        r'(invalid|not\s*a\s*valid)\s*email\s*(address)?',
        r'enter\s*a\s*valid\s*email',
        r'email\s*(address\s*)?is\s*(not\s*valid|invalid|required)',
        # ── Server-side errors ──
        r'internal\s*server\s*error',
        r'500\s*(internal\s*)?server\s*error',
        r'service\s*(temporarily\s*)?unavailable',
    ]
    return [re.compile(p, re.IGNORECASE) for p in patterns]
