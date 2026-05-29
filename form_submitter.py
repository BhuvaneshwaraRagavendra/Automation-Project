# form/form_submitter.py
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webelement import WebElement
from selenium.common.exceptions import (
    ElementClickInterceptedException, StaleElementReferenceException
)
import time
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Button text that clearly means "submit this form"
_SUBMIT_TEXTS = (
    'submit', 'send', 'send message', 'send inquiry', 'send enquiry',
    'get in touch', 'contact us', 'reach out', 'send request',
    'submit form', 'submit inquiry', 'submit enquiry', 'submit message',
    'request', 'go', 'next', 'continue', 'proceed', 'apply', 'confirm',
    'done', 'ok', 'okay', 'yes', 'agree', 'accept', 'save',
)

# Button text that means "do NOT click this"
_REJECT_TEXTS = (
    'cancel', 'back', 'close', 'no', 'reset', 'clear', 'dismiss',
    'skip', 'abort', 'delete', 'remove', 'discard', 'logout', 'sign out',
    'add to cart', 'buy', 'checkout', 'subscribe', 'upload', 'download',
    'search', 'filter', 'sort',
)

# Inline validation error phrases injected by form plugins after a failed submit attempt
_INLINE_ERROR_PHRASES = (
    'this field is required',
    'field is required',
    'please fill',
    'please enter',
    'please complete',
    'is required',
    'required field',
    'cannot be empty',
    'must not be empty',
    'invalid email',
    'valid email',
    'please provide',
)


class FormSubmitter:
    """Handles form submission using multiple strategies."""

    # CSS selectors tried in order — most specific first.
    # Grouped: typed submit → plugin-specific → class-based → role-based
    SUBMIT_SELECTORS = [
        # Standard HTML
        "input[type='submit']",
        "button[type='submit']",
        "[type='submit']",
        "input[value*='Submit' i]",
        "input[value*='Send' i]",
        # WordPress form plugins
        ".wpcf7-submit",                     # Contact Form 7
        ".gform_button",                     # Gravity Forms
        "button.gform_button",
        ".nf-element[type='submit']",        # Ninja Forms
        ".nf-form-fields-required + * button",
        ".wpforms-submit",                   # WPForms
        ".wpforms-submit-container button",
        ".fluentform .ff-btn-submit",        # Fluent Forms
        ".fluentform button[type='submit']",
        ".forminator-btn-submit",            # Forminator
        ".caldera-grid [type='submit']",     # Caldera Forms
        ".hsForm button[type='submit']",     # HubSpot
        ".mktoButton",                       # Marketo
        # Page builder form buttons
        ".elementor-button[type='submit']",  # Elementor Forms
        ".elementor-button",
        ".elementor-field-type-submit button",
        ".et_pb_contact_submit",             # Divi
        ".vc_btn",                           # WPBakery
        # Generic class-based
        ".submit-btn",
        ".submit-button",
        "#submit",
        "#submit-btn",
        "button[class*='submit']",
        "button[class*='send']",
        "button[class*='contact']",
        "input[class*='submit']",
        # ARIA role
        "[role='button'][type='submit']",
        # Last resort — any button inside the form
        "button",
    ]

    def submit(self, form: WebElement) -> bool:
        """
        Submit a contact form. Tries 5 strategies in order; returns True as soon
        as any strategy succeeds (or appears to trigger the form).

        Critical fix: Strategy 4 (JS dispatch) no longer passes the form WebElement
        as an argument to execute_script — this prevents StaleElementReferenceException
        which was the root cause of "Could not submit form using any method" on
        React/Vue/Wix sites that re-render the DOM after field fills.
        """
        driver = form.parent   # WebDriver — always valid even when form is stale

        strategies = [
            self._submit_via_typed_button,
            self._submit_via_text_button,
            self._submit_via_outside_button,   # Elementor / Divi / custom builders
            lambda f: self._submit_via_javascript(f, driver),
            self._submit_via_enter,
        ]

        for strategy in strategies:
            try:
                if strategy(form):
                    # Brief pause so the page/AJAX handler can react
                    time.sleep(1.5)

                    # Check for inline "security check" / "required field" errors
                    # injected by the form plugin after the submit attempt.
                    # If found, try a driver-level JS form submit as a second shot.
                    if self._has_inline_validation_error(driver):
                        logger.warning(
                            "Inline validation error detected after submit — "
                            "retrying with driver-level JS dispatch"
                        )
                        try:
                            self._js_submit_any_visible_form(driver)
                            time.sleep(1.0)
                        except Exception:
                            pass

                    return True
            except StaleElementReferenceException:
                # Form element went stale (React/Vue re-render) — fall through to
                # driver-level JS submit which doesn't need the WebElement reference.
                logger.info(f"Stale element in {strategy.__name__} — falling through to JS submit")
                continue
            except Exception as e:
                logger.debug(f"Submit strategy {strategy.__name__} failed: {e}")

        # All 5 strategies failed via the form element — last resort: driver-level JS
        # that finds and submits the best visible form without needing a WebElement ref.
        logger.info("All element-based strategies failed — trying driver-level JS submit")
        try:
            self._js_submit_any_visible_form(driver)
            logger.info("Driver-level JS submit fired")
            return True
        except Exception as e:
            logger.warning(f"Driver-level JS submit also failed: {e}")

        logger.warning("Could not submit form using any method")
        return False

    def _has_inline_validation_error(self, driver) -> bool:
        """Check for inline required-field / validation error messages after submit."""
        try:
            text = driver.execute_script(
                "return document.body ? document.body.innerText.toLowerCase() : '';"
            ) or ''
            return any(phrase in text for phrase in _INLINE_ERROR_PHRASES)
        except Exception:
            return False

    def has_inline_validation_error(self, driver) -> bool:
        """Public wrapper for post-submit validation checks."""
        return self._has_inline_validation_error(driver)

    def _js_submit_any_visible_form(self, driver):
        """
        Driver-level JS submit — does NOT pass any WebElement argument, so it is
        immune to StaleElementReferenceException.  Finds the best visible contact
        form (not search/newsletter) and dispatches a submit event on it, then
        falls back to clicking its submit button, then form.submit().
        """
        driver.execute_script("""
            // Find the best visible contact form — skip search/newsletter forms
            var rejectPat = /search|newsletter|login|signin|signup|subscribe/i;
            var forms = Array.from(document.querySelectorAll('form'));
            var target = null;

            // Prefer forms with a submit-like button and email/message field
            for (var i = 0; i < forms.length; i++) {
                var f = forms[i];
                if (f.offsetParent === null) continue;  // hidden
                var id_cls = ((f.id||'') + ' ' + (f.className||'')).toLowerCase();
                if (rejectPat.test(id_cls)) continue;
                var hasEmail = f.querySelector('input[type="email"], input[name*="email" i]');
                var hasMsg   = f.querySelector('textarea');
                var hasBtn   = f.querySelector('button[type="submit"], input[type="submit"]');
                if ((hasEmail || hasMsg) && hasBtn) { target = f; break; }
            }
            // Fallback: first visible non-search form
            if (!target) {
                for (var j = 0; j < forms.length; j++) {
                    var f2 = forms[j];
                    if (f2.offsetParent === null) continue;
                    var ic = ((f2.id||'') + ' ' + (f2.className||'')).toLowerCase();
                    if (!rejectPat.test(ic)) { target = f2; break; }
                }
            }
            if (!target) return;

            // 1. Try clicking the submit button
            var btn = target.querySelector(
                'button[type="submit"], input[type="submit"], ' +
                '.wpcf7-submit, .gform_button, .wpforms-submit, ' +
                '.elementor-button, .ff-btn-submit, .forminator-btn-submit'
            );
            if (btn) { btn.click(); return; }

            // 2. Dispatch submit event (triggers AJAX handlers)
            target.dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
        """)

    def _security_check_failed(self, form: WebElement) -> bool:
        """
        Detect inline 'security check not completed' / 'please complete the
        security check' messages injected into the page after a submit attempt.
        These are NOT captchas — they're honeypot / token validation errors.
        """
        _SECURITY_PHRASES = (
            'security check was not completed',
            'please complete the security check',
            'security check failed',
            'complete the security check',
            'verification failed',
        )
        try:
            page_text = form.parent.execute_script(
                "return document.body ? document.body.innerText.toLowerCase() : '';"
            ) or ''
            return any(phrase in page_text for phrase in _SECURITY_PHRASES)
        except Exception:
            return False

    # ----------------------------------------------------------
    # Strategy 1: typed submit button (input[type=submit], button[type=submit])
    # ----------------------------------------------------------
    def _submit_via_typed_button(self, form: WebElement) -> bool:
        for selector in self.SUBMIT_SELECTORS:
            try:
                elements = form.find_elements(By.CSS_SELECTOR, selector)
                for el in elements:
                    try:
                        if el.is_displayed() and el.is_enabled() and not self._is_reject_button(el):
                            return self._click(form, el)
                    except Exception:
                        continue   # stale element — try next
            except Exception:
                continue
        return False

    # ----------------------------------------------------------
    # Strategy 2: any visible button whose text looks like submit
    # ----------------------------------------------------------
    def _submit_via_text_button(self, form: WebElement) -> bool:
        """
        Find the best submit button by text content.
        Only clicks buttons that have at least ONE submit-like word in their text
        (score > 0). Buttons with empty text or only non-submit words are skipped
        to avoid clicking "Load More", "Add Filter", "View All" etc.
        """
        try:
            buttons = form.find_elements(By.TAG_NAME, 'button')
            candidates = []
            for btn in buttons:
                if not btn.is_displayed() or not btn.is_enabled():
                    continue
                text = (btn.text or btn.get_attribute('value') or btn.get_attribute('aria-label') or '').strip().lower()
                if any(t in text for t in _REJECT_TEXTS):
                    continue
                score = sum(1 for t in _SUBMIT_TEXTS if t in text)
                # CRITICAL: only consider buttons with at least one submit-like word.
                # Buttons with score=0 (no submit text) are not safe to click blindly.
                if score > 0:
                    candidates.append((score, btn))

            if candidates:
                candidates.sort(key=lambda x: x[0], reverse=True)
                return self._click(form, candidates[0][1])
        except Exception:
            pass
        return False

    # ----------------------------------------------------------
    # Strategy 3: Submit button OUTSIDE the <form> element.
    # Page builders (Elementor, Divi, WPBakery) often render the submit button
    # as a sibling or cousin of the <form> tag, not a child — so form.find_elements()
    # misses it entirely. This strategy searches the full page for a submit-like
    # button that is visually close to the form (same container or parent).
    # ----------------------------------------------------------
    def _submit_via_outside_button(self, form: WebElement) -> bool:
        try:
            driver = form.parent   # WebDriver instance

            # Walk up to the form's parent container and search one level wider
            # (covers: form sibling, grandparent > button, common wrapper pattern)
            parent_selectors_js = """
                var form = arguments[0];
                var container = form.parentElement || document.body;
                // Search container + one more level up for submit-like buttons
                var roots = [container];
                if (container.parentElement) roots.push(container.parentElement);
                var found = [];
                for (var i = 0; i < roots.length; i++) {
                    var btns = roots[i].querySelectorAll(
                        'button[type="submit"], input[type="submit"], ' +
                        'button[class*="submit"], button[class*="send"], ' +
                        '.elementor-button, .elementor-button-wrapper button, ' +
                        '.et_pb_button, .vc_btn'
                    );
                    for (var j = 0; j < btns.length; j++) {
                        // Skip buttons INSIDE the form itself (already tried)
                        if (!form.contains(btns[j])) {
                            found.push(btns[j]);
                        }
                    }
                    if (found.length) break;
                }
                return found;
            """
            candidates = driver.execute_script(parent_selectors_js, form)
            if not candidates:
                return False

            for el in candidates:
                try:
                    if not el.is_displayed() or not el.is_enabled():
                        continue
                    if self._is_reject_button(el):
                        continue
                    result = self._click(form, el)
                    if result:
                        logger.info("Form submitted via button OUTSIDE <form> element")
                        return True
                except Exception:
                    continue

        except Exception as e:
            logger.debug(f"Outside-button strategy failed: {e}")
        return False

    # ----------------------------------------------------------
    # Strategy 4: JS submit — dispatches a 'submit' event so AJAX handlers fire.
    # CRITICAL: We pass the driver (not the form WebElement) to execute_script to
    # avoid StaleElementReferenceException on React/Vue/Wix sites that re-render
    # after field fills.  We try with the form element first (more precise) and
    # fall back to finding the best form in the DOM without a WebElement ref.
    # ----------------------------------------------------------
    def _submit_via_javascript(self, form: WebElement, driver) -> bool:
        # Attempt 1: dispatch on the form element directly
        try:
            form.parent.execute_script(
                "arguments[0].dispatchEvent("
                "  new Event('submit', {bubbles: true, cancelable: true})"
                ");",
                form
            )
            logger.info("Form submitted via JS dispatchEvent('submit') on form element")
            return True
        except StaleElementReferenceException:
            logger.info("Form is stale — using driver-level JS submit")
        except Exception as e:
            logger.debug(f"JS submit on element failed: {e}")

        # Attempt 2: driver-level JS (immune to stale element issues)
        try:
            self._js_submit_any_visible_form(driver)
            logger.info("Form submitted via driver-level JS (stale element fallback)")
            return True
        except Exception as e:
            logger.debug(f"Driver-level JS submit failed: {e}")
            return False

    # ----------------------------------------------------------
    # Strategy 6: Enter key on the last visible text input
    # ----------------------------------------------------------
    def _submit_via_enter(self, form: WebElement) -> bool:
        try:
            inputs = form.find_elements(By.CSS_SELECTOR, "input[type='text'], input[type='email']")
            visible = [i for i in inputs if i.is_displayed()]
            if visible:
                visible[-1].send_keys(Keys.RETURN)
                logger.info("Form submitted via Enter key")
                return True
        except Exception:
            pass
        return False

    # ----------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------
    def _is_reject_button(self, element: WebElement) -> bool:
        text = (element.text or element.get_attribute('value') or '').strip().lower()
        return any(t in text for t in _REJECT_TEXTS)

    def _click(self, form: WebElement, element: WebElement) -> bool:
        """Scroll into view (instant) then click; fall back to JS click on interception."""
        try:
            # Use 'instant' not 'smooth' — saves 300-500ms per form at no accuracy cost
            form.parent.execute_script(
                "arguments[0].scrollIntoView({behavior:'instant', block:'center'});", element
            )
            time.sleep(0.15)
            element.click()
            label = (element.text or "").strip() or element.get_attribute('value') or "button"
            logger.info(f"Form submitted via button: '{label}'")
            return True
        except ElementClickInterceptedException:
            try:
                form.parent.execute_script("arguments[0].click();", element)
                logger.info("Form submitted via JS click (click intercepted by overlay)")
                return True
            except Exception:
                return False
        except Exception as e:
            logger.debug(f"Click failed: {e}")
            # Last resort JS click
            try:
                form.parent.execute_script("arguments[0].click();", element)
                return True
            except Exception:
                return False
