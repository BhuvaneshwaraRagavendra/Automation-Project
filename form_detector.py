# form/form_detector.py
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from typing import Optional, List, Tuple
import logging
import time

logger = logging.getLogger(__name__)


class FormDetector:
    """
    Detects the best contact form on a page using negative filtering + scoring.
    Replaces the old 5-strategy approach that blindly returned the first <form>,
    which caused WordPress search forms to be submitted as contact messages.

    SPA/React/Vue support: waits up to 8 seconds for a <form> element to appear
    before concluding that no form exists on the page.
    """

    # Patterns in form id/class/action that mean it is NOT a contact form.
    # IMPORTANT: Keep these tight — false positives here hard-reject legitimate
    # contact forms and are the biggest source of "Form not found" failures.
    # Rules:
    #   - 'search'/'newsletter' are unambiguous → keep
    #   - 'subscribe' alone is too broad (contact forms on marketing sites often
    #     have class="contact-subscribe-form"). Use 'newsletter-subscribe' instead.
    #   - 'register'/'registration' alone hits "register-interest" forms.
    #     Use 'wp-registration', 'user-registration', 'account-register'.
    #   - 'comment'/'reply' alone can hit CF7 forms on blog pages.
    #     Only reject if they appear without any contact keyword.
    NEGATIVE_PATTERNS = [
        'search',
        'newsletter',
        'login',
        'signin',
        'sign-in',
        'signup',
        'sign-up',
        'newsletter-subscribe',   # was 'subscribe' — too broad
        'subscribe-newsletter',
        'wp-comment',             # was 'comment' — too broad
        'checkout',
        'payment',
        'wp-registration',        # was 'registration'/'register' — too broad
        'user-registration',
        'account-register',
        'forgot-password',
        'wp-login',
        'cart',
        'coupon',
        'promo',
        'wpsearch',
        'wp-search',
        's=',
    ]

    # Patterns in form id/class/action that indicate it IS a contact form
    POSITIVE_PATTERNS = [
        'contact', 'inquiry', 'enquiry', 'message', 'reach',
        'touch', 'feedback', 'support', 'quote', 'request',
        'mail', 'email', 'send', 'getintouch', 'get-in-touch',
        'wpcf7',        # Contact Form 7
        'gravity',      # Gravity Forms
        'ninja',        # Ninja Forms
        'formidable',   # Formidable Forms
        'wpforms',      # WPForms
        'cf7',
        # Additional page builders / form plugins
        'elementor',    # Elementor Forms
        'caldera',      # Caldera Forms
        'fluent',       # Fluent Forms (fluentform)
        'forminator',   # Forminator (WPMU DEV)
        'jetpack',      # Jetpack Contact Form
        'formstack',    # Formstack
        'hubspot',      # HubSpot embedded forms
        'pardot',       # Pardot / Salesforce forms
        'marketo',      # Marketo forms
        'typeform',     # Typeform embeds
    ]

    # Seconds to wait for a <form> tag to appear (handles React/Next.js/Vue/Wix SPAs).
    # 8s covers slow Wix/Squarespace/Webflow SPA hydration. FormDetector is called
    # after _wait_page_ready() has already waited for readyState + 0.8s, so 8s here
    # gives a generous total window without blocking fast sites (WebDriverWait exits
    # immediately once the form appears — it doesn't always wait the full 8s).
    FORM_WAIT_TIMEOUT = 8

    # Minimum iframe dimensions to consider (skips ad/tracker iframes)
    IFRAME_MIN_W = 100
    IFRAME_MIN_H = 80

    def find_form(self, driver: WebDriver) -> Optional[WebElement]:
        logger.info("Searching for contact form...")
        self._scroll_page(driver)

        # Wait for at least one <form> to appear in the DOM.
        # This is the critical fix for SPA sites (React, Vue, Next.js) where forms
        # are injected by JavaScript after the initial page load completes.
        try:
            WebDriverWait(driver, self.FORM_WAIT_TIMEOUT).until(
                EC.presence_of_element_located((By.TAG_NAME, "form"))
            )
        except Exception:
            # Lazy/SPA fallback: one extra deep-scroll + short wait before declaring no-form.
            try:
                self._scroll_page(driver)
                WebDriverWait(driver, 4).until(
                    EC.presence_of_element_located((By.TAG_NAME, "form"))
                )
            except Exception:
                logger.warning(
                    f"No <form> elements on page after waiting {self.FORM_WAIT_TIMEOUT}s — "
                    "checking iframes before giving up"
                )
                return self._find_in_iframes(driver)

        try:
            all_forms = driver.find_elements(By.TAG_NAME, "form")
        except Exception:
            return None

        if not all_forms:
            logger.warning("No <form> elements on page")
            return None

        # Score every form, collect (score, form) pairs.
        # Forms that fail is_displayed() are scrolled into view and rechecked once
        # before being skipped — this handles forms inside collapsed/lazy sections.
        scored: List[Tuple[int, WebElement]] = []
        for form in all_forms:
            try:
                visible = form.is_displayed()
                if not visible:
                    # Scroll the form into view and recheck — some forms sit below
                    # lazy-loaded content or inside collapsed containers.
                    try:
                        driver.execute_script(
                            "arguments[0].scrollIntoView({behavior:'instant', block:'center'});",
                            form
                        )
                        time.sleep(0.25)
                        visible = form.is_displayed()
                    except Exception:
                        pass
                if not visible:
                    continue
            except Exception:
                continue

            score = self._score_form(form)
            scored.append((score, form))

        if not scored:
            logger.warning("No visible forms on page — checking iframes")
            return self._find_in_iframes(driver)

        # Return highest-scoring form only if score > 0
        scored.sort(key=lambda x: x[0], reverse=True)
        best_score, best_form = scored[0]

        if best_score <= 0:
            logger.warning(f"Best form score is {best_score} — no suitable contact form in main DOM; checking iframes")
            return self._find_in_iframes(driver)

        logger.info(f"Contact form found (score: {best_score})")
        return best_form

    # ----------------------------------------------------------

    def _score_form(self, form: WebElement) -> int:
        """
        Score a single form. Positive = likely contact form. <=0 = reject.
        Hard reject returns -100 immediately.
        """
        score = 0

        # Gather identity strings from form-level attributes only.
        # Do NOT read outerHTML/innerHTML — that would include child input names
        # (e.g. name="search_query") which would false-trigger NEGATIVE_PATTERNS.
        form_id = (form.get_attribute('id') or '').lower()
        form_class = (form.get_attribute('class') or '').lower()
        form_action = (form.get_attribute('action') or '').lower()
        form_name = (form.get_attribute('name') or '').lower()
        # data-* attributes at the form element level (not its children)
        form_data_id = (form.get_attribute('data-form-id') or '').lower()
        form_data_type = (form.get_attribute('data-form-type') or '').lower()
        form_data_module = (form.get_attribute('data-module') or '').lower()
        combined = (
            f"{form_id} {form_class} {form_action} {form_name} "
            f"{form_data_id} {form_data_type} {form_data_module}"
        )

        # Hard reject: negative pattern found in any form-level identity attribute
        for neg in self.NEGATIVE_PATTERNS:
            if neg in combined:
                return -100

        # Positive identity signal (+4, count once)
        for pos in self.POSITIVE_PATTERNS:
            if pos in combined:
                score += 4
                break

        # Field-level signals
        try:
            has_email = bool(form.find_elements(
                By.CSS_SELECTOR,
                "input[type='email'], input[name*='email'], input[id*='email']"
            ))
            has_textarea = bool(form.find_elements(By.TAG_NAME, "textarea"))
            has_name = bool(form.find_elements(
                By.CSS_SELECTOR,
                "input[name*='name'], input[id*='name'], "
                "input[placeholder*='name' i], input[placeholder*='Name']"
            ))
            has_submit = bool(form.find_elements(
                By.CSS_SELECTOR,
                "input[type='submit'], button[type='submit'], button"
            ))
        except Exception:
            return -100

        # Phone field signal — contact forms very often ask for phone
        try:
            has_phone = bool(form.find_elements(
                By.CSS_SELECTOR,
                "input[type='tel'], input[name*='phone' i], input[name*='mobile' i], "
                "input[id*='phone' i], input[placeholder*='phone' i]"
            ))
        except Exception:
            has_phone = False

        # Subject/message field (separate from textarea)
        try:
            has_subject = bool(form.find_elements(
                By.CSS_SELECTOR,
                "input[name*='subject' i], input[id*='subject' i], "
                "input[placeholder*='subject' i], input[name*='message' i]"
            ))
        except Exception:
            has_subject = False

        # Multiple text inputs — strong signal for real contact forms
        try:
            text_inputs = form.find_elements(
                By.CSS_SELECTOR,
                "input[type='text'], input[type='email'], input[type='tel'], "
                "input:not([type])"
            )
            visible_text = [i for i in text_inputs if i.is_displayed()]
            many_inputs = len(visible_text) >= 3
        except Exception:
            visible_text = []
            many_inputs = False

        if has_email:
            score += 3
        if has_textarea:
            score += 3
        if has_name:
            score += 2
        if has_phone:
            score += 2   # strong contact signal alongside email
        if has_submit:
            score += 1
        if has_subject:
            score += 1   # subject field = very likely a contact form
        if many_inputs:
            score += 1   # 3+ inputs = not a simple search box

        # Strong signals: combinations that almost always mean contact form
        if has_email and has_textarea:
            score += 2   # email + message box = canonical contact form
        if has_email and has_phone:
            score += 1   # email + phone without textarea still likely contact
        if has_name and has_email:
            score += 1   # name + email = very likely contact

        # Form with neither email nor textarea is almost certainly not a contact form
        if not has_email and not has_textarea:
            score -= 5

        # Single visible text input with no textarea = search / subscribe box
        if len(visible_text) == 1 and not has_textarea:
            score -= 4

        return score

    # ----------------------------------------------------------

    def _scroll_page(self, driver: WebDriver):
        """
        Multi-step scroll to trigger lazy-loaded forms.
        Many contact forms are in the lower half of the page behind an
        IntersectionObserver — scrolling past them triggers the lazy render.
        Uses multiple incremental steps to trigger mid-page observers too.
        """
        try:
            driver.execute_script("""
                var h = document.body.scrollHeight;
                window.scrollTo(0, h * 0.3);
            """)
            time.sleep(0.1)
            driver.execute_script("""
                window.scrollTo(0, document.body.scrollHeight * 0.6);
            """)
            time.sleep(0.1)
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(0.15)
            driver.execute_script("window.scrollTo(0, 0);")
            time.sleep(0.1)
        except Exception as e:
            logger.debug(f"Scroll failed: {e}")

    def _find_in_iframes(self, driver: WebDriver) -> Optional[WebElement]:
        """
        Scan iframes for embedded contact forms (HubSpot, Pardot, Marketo, etc.).

        If a qualifying form is found the driver stays in that iframe context so
        callers (FieldExtractor, FormFiller, FormSubmitter) can interact with it
        directly. The caller is responsible for calling
        driver.switch_to.default_content() after form processing.

        Returns the form WebElement (in iframe context) or None.
        """
        try:
            iframes = driver.find_elements(By.TAG_NAME, "iframe")
        except Exception:
            return None

        for iframe in iframes:
            try:
                # Skip tiny/hidden iframes (ad trackers, analytics pixels, etc.)
                try:
                    size = iframe.size
                    if size.get("width", 0) < self.IFRAME_MIN_W or size.get("height", 0) < self.IFRAME_MIN_H:
                        continue
                    if not iframe.is_displayed():
                        continue
                except Exception:
                    continue

                driver.switch_to.frame(iframe)

                try:
                    # Wait briefly for the iframe content to load (Wix, HubSpot, etc.
                    # render forms via JS after the iframe itself is mounted).
                    try:
                        WebDriverWait(driver, 3).until(
                            EC.presence_of_element_located((By.TAG_NAME, "form"))
                        )
                    except Exception:
                        pass  # no form in this iframe — checked below

                    # Quick check: any <form> at all?
                    forms = driver.find_elements(By.TAG_NAME, "form")
                    if not forms:
                        driver.switch_to.default_content()
                        continue

                    for form in forms:
                        try:
                            if not form.is_displayed():
                                continue
                            score = self._score_form(form)
                            if score > 0:
                                logger.info(f"Contact form found in iframe (score: {score})")
                                # Stay in iframe context — caller handles default_content()
                                return form
                        except Exception:
                            continue

                    # No suitable form in this iframe — move on
                    driver.switch_to.default_content()

                except Exception:
                    driver.switch_to.default_content()
                    continue

            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
                continue

        return None

    def _is_valid_form(self, element: WebElement) -> bool:
        """Kept for backwards compatibility — not used by find_form()."""
        try:
            if element.tag_name.lower() != "form":
                parent = element.find_element(By.XPATH, "ancestor::form")
                return parent.is_displayed()
            return element.is_displayed()
        except Exception:
            return False
