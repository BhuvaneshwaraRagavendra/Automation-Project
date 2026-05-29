# page_contact_handler.py
"""
Page Contact Handler Module
Main orchestrator for detecting, filling, and submitting contact forms on a page
"""

import time
import logging
import threading
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime
from .human_behavior import HumanBehavior
from .form_detector import FormDetector
from .field_extractor import FieldExtractor, FormField
from .form_filler import FormFiller
from .form_submitter import FormSubmitter
from .success_detector import SuccessDetector
from .result_logger import ResultLogger
from .field_type_detector import FieldTypeDetector
from .page_context_extractor import PageContextExtractor
from .config import AppConfig
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

logger = logging.getLogger(__name__)


class PageContactHandler:
    """Main handler for contact form submission on a single page"""

    def __init__(self, driver, data, config: Optional[AppConfig] = None):
        """
        Initialize the page contact handler
        
        Args:
            driver: Selenium WebDriver instance
            config: Application configuration (optional)
        """
        self.driver = driver
        self.data = data
        self.config = config or AppConfig.default()
        
        # Initialize components
        self.form_detector = FormDetector()
        self.field_extractor = FieldExtractor()
        self.form_filler = FormFiller(self.data, delay_range=(0.09, 0.15))
        self.form_submitter = FormSubmitter()
        self.success_detector = SuccessDetector()
        self.field_type_detector = FieldTypeDetector()
        self.result_logger = ResultLogger(self.config.storage)
        self.context_extractor = PageContextExtractor()

        # State
        self.original_url = None
        self.form_element = None
        self.form_fields = []
        self.filled_details = {}
        self.result = {}
        self.page_context = {}    # populated in process_page() after page load
        

    
    def process_page(self) -> Dict[str, Any]:
        """
        Process the current page or navigate to URL and process
        
        Args:
            data: URL to navigate to (if provided)
            
        Returns:
            Dictionary with processing results
        """
        try:
            # Initialize result structure
            self.result = self._create_result_template()

            # Get current URL
            if not self.result.get('url'):
                self.result['url'] = self.driver.current_url

            self.original_url = self.driver.current_url
            self.result['initial_url'] = self.original_url
            self.result['page_title'] = self.driver.title

            # ── Wait for page to be fully ready before doing anything ────────
            self._wait_page_ready()

            # ── Read the page like a human would ─────────────────────────────
            # Extract business type, company name, and services before touching
            # the form so we can craft a contextually relevant message and pick
            # appropriate dropdown values for this specific business.
            try:
                self.page_context = self.context_extractor.extract(self.driver)
                # Live-update the value generator so subsequent generate() calls
                # use the page context even though FormFiller was created in __init__
                self.form_filler.value_generator.page_context = self.page_context
                logger.info(
                    f"Page context: type={self.page_context.get('business_type','general')!r} "
                    f"company={self.page_context.get('company_name','')!r} "
                    f"services={self.page_context.get('services', [])[:2]}"
                )
            except Exception as _ctx_err:
                logger.debug(f"Page context extraction failed (non-fatal): {_ctx_err}")

            # Human behavior simulation (dismiss cookie banners, etc.)
            # Wrapped in a thread with a 5s timeout — a broken page can cause
            # element interactions to hang indefinitely without this guard.
            try:
                _hb_done = threading.Event()
                def _run_hb(_ev=_hb_done):
                    try:
                        HumanBehavior(self.driver).perform()
                    except Exception:
                        pass
                    finally:
                        _ev.set()
                _hb_t = threading.Thread(target=_run_hb, daemon=True)
                _hb_t.start()
                _hb_t.join(timeout=5)
                if not _hb_done.is_set():
                    logger.debug("HumanBehavior timed out after 5s — continuing")
            except Exception as e:
                logger.warning(f"Human behavior simulation failed: {e}")

            # Step 1: Detect form
            if not self._detect_form():
                self._set_failure("Form not found on page", "no_form")
                self._log_result()
                return False, "no form"

            # Step 2: Handle captcha (attempt solve if API key set, else skip)
            # Check captcha presence before calling handle so we know whether to
            # re-detect the form afterwards (reCAPTCHA callbacks re-render the DOM,
            # making self.form_element stale if we don't refresh it).
            _captcha_was_present = self._captcha_present()
            if self._handle_captcha_in_form():
                self._set_failure("Captcha detected — could not solve", "captcha_unsolved")
                self._log_result()
                return False, "form bot detected"

            # Step 2b: Re-detect form if captcha was just solved.
            # reCAPTCHA / hCaptcha callbacks fire a DOM re-render after token injection
            # which invalidates the Selenium WebElement reference we stored in
            # self.form_element.  Re-running _detect_form() gets a fresh reference.
            if _captcha_was_present:
                logger.info("Captcha was solved — re-detecting form to refresh DOM reference")
                time.sleep(1.2)   # let the captcha callback finish re-rendering
                if not self._detect_form():
                    self._set_failure("Form disappeared after captcha solve", "no_form")
                    self._log_result()
                    return False, "no form after captcha"

            # Step 3: Extract form fields
            self.result['form_found'] = True
            if not self._extract_form_fields():
                self._set_failure("No form fields found", "no_fields")
                self._log_result()
                return False, "no fields"

            # Step 4: Fill form fields
            if not self._fill_form():
                self._set_failure("Failed to fill form fields", "fill_failed")
                self._log_result()
                return False, "fill failed"

            self.result['form_filled'] = True

            # Step 4b: Handle multi-step / wizard forms
            # If a "Next" / "Continue" button is present instead of a Submit button,
            # we advance through each step, filling fields as they appear.
            self._advance_multi_step_form()

            # Step 5: Submit form
            if not self._submit_form():
                category = "validation_error" if self.result.get("inline_error_detected") else "submit_not_triggered"
                self._set_failure("Form submission failed", category)
                return False, "submit failed"

            self.result['form_submitted'] = True

            # Step 6: Detect success
            self._detect_submission_success()

            # Step 7: Log result
            self._log_result()

            success = self.result.get('success', False)
            # When success=False, prefer success_reason (set by the success detector,
            # e.g. "No success indicators found within timeout") over error (which may
            # be None when the failure came from detection rather than an exception).
            reason = (
                self.result.get('success_reason', 'unknown')
                if success
                else (self.result.get('success_reason') or self.result.get('error') or 'failed')
            )
            logger.info(f"Page processing completed: {'SUCCESS' if success else 'FAILED'} — {reason}")
            return success, reason

        except Exception as e:
            logger.error(f"Error processing page: {e}", exc_info=True)
            self._set_failure(str(e), "exception")
            self.result_logger.log_submission(self.result)
            return False, str(e)

        finally:
            # If form was inside an iframe, switch back to the main document.
            # This is always safe to call — no-op when already in main context.
            try:
                self.driver.switch_to.default_content()
            except Exception:
                pass

    def _wait_page_ready(self):
        """
        Wait for the page to be fully rendered before touching it.
        Handles static sites, SPAs (React/Next.js/Vue/Wix/Squarespace), and slow CDNs.

        Strategy:
        1. Wait for document.readyState == 'complete' (HTML + blocking scripts done)
        2. Check if a SPA framework is still hydrating (any loading spinner visible)
        3. Small fixed pause so React/Vue/Wix JS has time to mount form components
        """
        from selenium.webdriver.support import expected_conditions as EC

        # Step 1: document ready (max 8s)
        try:
            WebDriverWait(self.driver, 8).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
        except Exception:
            pass

        # Step 2: Wait for any visible loading spinner/overlay to vanish (max 4s total).
        # We first check which selectors actually have a VISIBLE element, then wait
        # only for those. This avoids the previous bug where EC.invisibility_of_element_located
        # returned True immediately for absent elements (breaking after the first selector
        # even if the page had a .spinner but no .loading element).
        loading_selectors = [
            ".loading", "#loading", ".loader", "#loader",
            ".spinner", "#spinner", ".preloader", "#preloader",
            "[class*='loading-overlay']", "[class*='page-loader']",
            "[class*='site-loader']", "[class*='pageLoader']",
            "[class*='loading-screen']", "[class*='splash']",
        ]
        for sel in loading_selectors:
            try:
                # Only wait for invisibility if the element is currently VISIBLE
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                visible = any(e.is_displayed() for e in els if e)
                if visible:
                    WebDriverWait(self.driver, 4).until(
                        EC.invisibility_of_element_located((By.CSS_SELECTOR, sel))
                    )
                    break  # one overlay found and dismissed — move on
            except Exception:
                pass

        # Step 3: Dismiss any JavaScript alert/confirm/prompt dialogs that appeared
        # during page load (common on old WordPress sites, popups, etc.).
        # An unhandled alert blocks ALL subsequent Selenium calls — driver appears stuck.
        try:
            from selenium.webdriver.common.alert import Alert
            Alert(self.driver).dismiss()
            logger.debug("Dismissed JS dialog during page-ready wait")
        except Exception:
            pass  # no dialog present — normal

        # Step 4: Brief fixed pause for SPA JS to mount form components after readyState.
        # Wix, Squarespace, Webflow etc. render content via JS after readyState is 'complete'.
        # 0.8s is enough for most — FormDetector's 4s WebDriverWait handles the rest.
        time.sleep(0.8)

        # Step 5: Dismiss any dialog that appeared DURING the SPA hydration pause.
        try:
            from selenium.webdriver.common.alert import Alert
            Alert(self.driver).dismiss()
        except Exception:
            pass

    def _handle_captcha_in_form(self) -> bool:
        """
        Detect captcha and attempt to solve it.

        Strategy (in order):
        1. No captcha  → proceed (return False)
        2. 2captcha API key set → solve via API (return False on success)
        3. reCAPTCHA v3 badge only (invisible) → proceed anyway; v3 rarely blocks
        4. Cloudflare Turnstile/hCaptcha visible → skip and let form submit;
           some sites validate server-side but don't visually block the form.
        5. Hard drag-and-drop / image-selection CAPTCHAs with no API key → abandon

        Returns True  → captcha present AND could not be handled (abandon form).
        Returns False → no captcha, OR captcha was handled.
        """
        if not self._captcha_present():
            return False  # no captcha — proceed normally

        logger.warning("Captcha detected in form")
        self.result['failure_category'] = 'captcha_required'
        api_key = getattr(self.config.submission, 'captcha_api_key', '')

        # ── Strategy 1: solve via 2captcha ────────────────────────────────────
        if api_key:
            try:
                from .captcha_solver import CaptchaSolver
                solver = CaptchaSolver(api_key)
                solved = solver.solve_any(
                    self.driver, self.driver.current_url
                )
                self.result['captcha_type_detected'] = solver.last_detection.get('captcha_type')
                if solved:
                    logger.info("Captcha solved via 2captcha — continuing")
                    return False
            except Exception as e:
                logger.error(f"Captcha solver error: {e}")

        # ── Strategy 2: reCAPTCHA v3 (invisible badge) — proceed anyway ───────
        # v3 is score-based; the badge is visible but the user never interacts.
        # Submitting without solving works on many sites that have a lenient
        # v3 threshold (score > 0.3) — the form processes server-side.
        try:
            v3_only = (
                bool(self.form_element.find_elements(By.CSS_SELECTOR, ".grecaptcha-badge"))
                and not bool(self.form_element.find_elements(
                    By.CSS_SELECTOR, ".g-recaptcha, .h-captcha, .cf-turnstile"
                ))
            )
            if v3_only:
                logger.info("reCAPTCHA v3 badge detected (score-based) — proceeding")
                return False
        except Exception:
            pass

        # ── Strategy 3: Click reCAPTCHA v2 checkbox directly ─────────────────
        # Two distinct outcomes based on whether the widget rendered at all:
        #
        # A) Anchor iframe NOT found after 6 s:
        #    reCAPTCHA JS detected automation and silently refused to render the
        #    widget — the <div data-sitekey> exists in the HTML but the iframe
        #    was never injected.  In this case we PROCEED with form submission:
        #    the server often doesn't enforce reCAPTCHA when its own widget
        #    failed to load, so the submission may succeed.
        #
        # B) Anchor iframe found → checkbox clicked → token received:
        #    undetected_chromedriver auto-passed → PROCEED.
        #
        # C) Anchor iframe found → checkbox clicked → NO token after 5 s:
        #    Image/grid challenge appeared — cannot be solved without 2captcha
        #    API → ABANDON (return True).
        _anchor_found = False
        try:
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.webdriver.common.action_chains import ActionChains

            # ── Pre-render trigger: scroll widget into view + mouse hover ─────
            # reCAPTCHA's JS uses the Intersection Observer API — the checkbox
            # iframe is only injected when the .g-recaptcha div enters the
            # browser viewport.  Moving the mouse over it also fires pointer
            # events that reCAPTCHA uses to score the session as human.
            # Without this, the widget never initialises in automation even
            # though undetected_chromedriver patches the webdriver flag.
            try:
                captcha_div = None
                for _sel in (".g-recaptcha", "[data-sitekey]"):
                    _els = self.driver.find_elements(By.CSS_SELECTOR, _sel)
                    if _els:
                        captcha_div = _els[0]
                        break
                if captcha_div:
                    # Scroll the widget to the vertical centre of the viewport
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({behavior:'instant',block:'center'});",
                        captcha_div
                    )
                    time.sleep(0.8)
                    # Move mouse over the widget div (triggers pointer-enter events)
                    try:
                        ActionChains(self.driver).move_to_element(captcha_div).pause(0.3).perform()
                    except Exception:
                        pass
                    time.sleep(1.2)  # give reCAPTCHA JS time to observe and initialise
            except Exception:
                pass

            # Now wait up to 8 s for the anchor iframe to be injected
            try:
                anchor_iframes = WebDriverWait(self.driver, 8).until(
                    lambda d: d.find_elements(
                        By.CSS_SELECTOR, "iframe[src*='recaptcha/api2/anchor']"
                    )
                )
            except Exception:
                anchor_iframes = []

            if anchor_iframes:
                # Case B / C — widget rendered
                _anchor_found = True
                self.driver.switch_to.frame(anchor_iframes[0])
                _clicked = False
                try:
                    checkbox = WebDriverWait(self.driver, 5).until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "#recaptcha-anchor"))
                    )
                    checkbox.click()
                    _clicked = True
                    logger.info("Clicked reCAPTCHA v2 checkbox — waiting for auto-pass")
                except Exception as _click_err:
                    logger.debug(f"reCAPTCHA checkbox click failed: {_click_err}")
                finally:
                    self.driver.switch_to.default_content()

                if _clicked:
                    # Poll up to 5 s for token (auto-pass)
                    for _ in range(5):
                        time.sleep(1)
                        try:
                            token = self.driver.execute_script(
                                "var el=document.getElementById('g-recaptcha-response');"
                                "return el ? el.value : '';"
                            )
                            if token and len(token) > 10:
                                logger.info("reCAPTCHA v2 auto-passed — token received")
                                return False   # Case B — proceed
                        except Exception:
                            pass
                    # Case C — image challenge appeared; no token arrived
                    logger.warning(
                        "reCAPTCHA v2 image challenge appeared — "
                        "need 2captcha API key to solve"
                    )
                    self.result['captcha_type_detected'] = 'recaptcha_v2'
                    return True  # abandon: unsolvable without API

            else:
                # Case A — widget did not render in automated browser.
                # Proceed: server may not validate reCAPTCHA when its widget
                # script failed to initialise.
                logger.info(
                    "reCAPTCHA widget did not render in automated browser — "
                    "submitting form without captcha token"
                )
                self.result['captcha_type_detected'] = 'recaptcha_v2'
                return False  # proceed

        except Exception as _v2_err:
            logger.debug(f"reCAPTCHA v2 strategy error: {_v2_err}")
            try:
                self.driver.switch_to.default_content()
            except Exception:
                pass

        # ── Strategy 4: Turnstile / hCaptcha auto-token check ─────────────────
        # Reached only when Strategy 3 hit an unexpected exception (not the
        # normal no-widget or image-challenge paths).
        # Cloudflare Turnstile and hCaptcha sometimes auto-solve for low-risk
        # browsers — check if the hidden response field was populated.
        try:
            time.sleep(3)
            auto_tokens = [
                self.driver.execute_script(
                    "var el=document.querySelector('[name=\"cf-turnstile-response\"]');"
                    "return el ? el.value : '';"
                ),
                self.driver.execute_script(
                    "var el=document.querySelector('[name=\"h-captcha-response\"]');"
                    "return el ? el.value : '';"
                ),
                self.driver.execute_script(
                    "var el=document.getElementById('g-recaptcha-response');"
                    "return el ? el.value : '';"
                ),
            ]
            if any(t for t in auto_tokens if t and len(t) > 10):
                logger.info("Captcha auto-completed (token detected) — proceeding")
                return False
        except Exception:
            pass

        # ── Fallback: proceed anyway ───────────────────────────────────────────
        # If we reach here the captcha type is unknown or couldn't be classified.
        # Attempt submission regardless — worst case the server rejects it and
        # the success detector records a failure (same outcome as abandoning, but
        # gives the site a chance to accept the form).
        logger.info("Captcha unresolved — attempting form submission anyway")
        return False

    def _captcha_present(self) -> bool:
        """
        Detect presence of active captcha widgets associated with the current form.

        Searches BOTH inside the form element AND at page level, because page builders
        (Elementor, Divi, Gravity Forms) sometimes render the captcha widget as a
        sibling of the <form> tag rather than a child — so form.find_elements() misses it.

        IMPORTANT: Do NOT use outerHTML string matching — CF7 always includes a hidden
        field named '_wpcf7_recaptcha_response' even when NO reCAPTCHA widget is active,
        which caused every CF7 form to be false-positive detected.
        """
        CAPTCHA_SELECTORS = [
            ".g-recaptcha",                         # reCAPTCHA v2 widget div
            "[data-sitekey]",                       # any captcha widget with a site key
            ".h-captcha",                           # hCaptcha widget div
            ".cf-turnstile",                        # Cloudflare Turnstile
            "iframe[src*='recaptcha']",             # reCAPTCHA iframe
            "iframe[src*='hcaptcha']",              # hCaptcha iframe
            "iframe[src*='challenges.cloudflare']", # Turnstile iframe
            "iframe[src*='turnstile']",             # Turnstile (alternative src)
            ".grecaptcha-badge",                    # reCAPTCHA v3 floating badge
        ]

        def _visible_match(root, selectors):
            for sel in selectors:
                try:
                    for el in root.find_elements(By.CSS_SELECTOR, sel):
                        try:
                            if el.is_displayed():
                                logger.debug(f"Captcha widget detected ({sel})")
                                return True
                        except Exception:
                            continue
                except Exception:
                    continue
            return False

        # 1. Search inside the form element
        try:
            if _visible_match(self.form_element, CAPTCHA_SELECTORS):
                return True
        except Exception:
            pass

        # 2. Search at page level — catches captchas rendered OUTSIDE the <form>
        #    tag (common in Elementor, Divi, some Gravity Forms configurations).
        #    We exclude the v3 badge check here to avoid false positives from
        #    site-wide reCAPTCHA v3 badges that are not tied to this form.
        PAGE_CAPTCHA_SELECTORS = [
            ".g-recaptcha",
            ".h-captcha",
            ".cf-turnstile",
            "iframe[src*='recaptcha/api2/anchor']",   # v2 checkbox iframe specifically
            "iframe[src*='recaptcha/api2/bframe']",   # v2 challenge iframe
            "iframe[src*='hcaptcha']",
            "iframe[src*='challenges.cloudflare']",
        ]
        try:
            if _visible_match(self.driver, PAGE_CAPTCHA_SELECTORS):
                return True
        except Exception:
            pass

        # 3. Drag-and-drop / image-puzzle CAPTCHAs
        PUZZLE_SELECTORS = [
            "[class*='captcha'][class*='puzzle']",
            "[class*='drag'][class*='captcha']",
            "[class*='slider'][class*='captcha']",
            "canvas[class*='captcha']",
            "[id*='captcha'][id*='image']",
            ".arkose-challenge",
            ".FunCaptcha",
            "iframe[src*='arkoselabs']",
            "iframe[src*='funcaptcha']",
        ]
        try:
            if _visible_match(self.driver, PUZZLE_SELECTORS):
                return True
        except Exception:
            pass

        # 4. Pre-render detection: [data-sitekey] div is in the original HTML
        # immediately, but the reCAPTCHA/hCaptcha JS injects the iframe
        # asynchronously.  Between page-ready and widget-init there is a window
        # where all iframe-based selectors miss the widget.  We close that gap by
        # checking for a real sitekey attribute on any element — no visibility
        # check required.  Real sitekeys are 40 chars; we require > 20 to avoid
        # false positives from short data-* attributes.
        try:
            for el in self.driver.find_elements(By.CSS_SELECTOR, "[data-sitekey]"):
                try:
                    key = el.get_attribute("data-sitekey") or ''
                    if len(key) > 20:
                        logger.debug(f"Captcha sitekey found (pre-render): {key[:12]}…")
                        return True
                except Exception:
                    continue
        except Exception:
            pass

        return False

    def _create_result_template(self) -> Dict[str, Any]:
        """Create result template dictionary"""
        return {
            'url': '',
            'timestamp': datetime.now().isoformat(),
            'success': False,
            'form_found': False,
            'form_filled': False,
            'form_submitted': False,
            'submission_success': False,
            'success_reason': '',
            'error': None,
            'initial_url': None,
            'final_url': None,
            'page_title': None,
            'filled_fields': 0,
            'filled_details': {},
            'form_summary': {},
            'failure_category': None,
            'captcha_type_detected': None,
            'inline_error_detected': False,
        }

    def _set_failure(self, message: str, category: str):
        self.result['error'] = message
        self.result['success'] = False
        self.result['failure_category'] = category
    
    
    def _detect_form(self) -> bool:
        """Detect form on the page"""
        try:
            logger.info("Detecting form on page...")
            self.form_element = self.form_detector.find_form(self.driver)
            
            if self.form_element:
                logger.info(f"Form found: {self.form_element.tag_name}")

                # Scroll form into view so all fields are accessible and visible.
                # Use 'instant' not 'smooth' — smooth scrolling triggers bot-detection
                # heuristics on Cloudflare-protected sites and wastes 300-500ms.
                try:
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({behavior:'instant', block:'center'});",
                        self.form_element
                    )
                    time.sleep(0.2)
                except Exception:
                    pass

                # Add form summary to result
                self.result['form_summary']['tag_name'] = self.form_element.tag_name
                self.result['form_summary']['id'] = self.form_element.get_attribute('id')
                self.result['form_summary']['class'] = self.form_element.get_attribute('class')
                self.result['form_summary']['action'] = self.form_element.get_attribute('action')
                
                return True
            else:
                logger.warning("No form detected on page")
                return False
                
        except Exception as e:
            logger.error(f"Error detecting form: {e}")
            return False
    
    def _extract_form_fields(self) -> bool:
        """Extract all fields from the form"""
        try:
            logger.info("Extracting form fields...")
            self.form_fields = self.field_extractor.extract_fields(self.form_element)
            
            if not self.form_fields:
                logger.warning("No form fields extracted")
                return False
            
            logger.info(f"Extracted {len(self.form_fields)} form fields")
            
            # Add field summary to result
            self.result['form_summary']['total_fields'] = len(self.form_fields)
            self.result['form_summary']['field_types'] = {}
            
            for field in self.form_fields:
                field_type = field.field_type
                self.result['form_summary']['field_types'][field_type] = \
                    self.result['form_summary']['field_types'].get(field_type, 0) + 1
            
            return True
            
        except Exception as e:
            logger.error(f"Error extracting form fields: {e}")
            return False
    
    def _fill_form(self) -> bool:
        """Fill all form fields with generated values"""
        try:
            logger.info("Filling form fields...")

            # Fill the form
            self.filled_details = self.form_filler.fill_form(self.form_fields)

            if not self.filled_details:
                logger.warning("No fields were filled")
                return False

            # Update result
            self.result['filled_fields'] = len(self.filled_details)
            self.result['filled_details'] = self.filled_details

            logger.info(f"Filled {self.result['filled_fields']} fields")

            # Log what was filled
            for field_name, details in self.filled_details.items():
                value_preview = str(details['value'])[:50] + "..." if len(str(details['value'])) > 50 else str(details['value'])
                logger.debug(f"  {field_name} ({details['type']}): {value_preview}")

            # ── Ensure all required / consent checkboxes are ticked ──────────
            # This is a safety net: if the standard fill pass missed a checkbox
            # because its label was not found, we force-tick all unchecked
            # checkboxes inside the form via JS.  Most contact forms have at most
            # one or two checkboxes (consent/terms), so ticking them all is safe.
            self._ensure_checkboxes_ticked()

            # ── Inline validation error correction ────────────────────────────
            # Some forms run JS validation the instant a field loses focus and
            # mark fields with aria-invalid or .error classes.  Scan for these
            # and re-fill any offending fields with corrected values so the form
            # is clean before we click Submit.
            fixed = self._fix_inline_errors()
            if fixed:
                logger.info(f"Inline error correction: fixed {fixed} field(s)")

            return True

        except Exception as e:
            logger.error(f"Error filling form: {e}")
            return False

    # ── Multi-step form handling ──────────────────────────────────────────────

    # Text tokens that indicate a "Next step" button (not a final Submit).
    # Lower-case, partial match.
    _NEXT_STEP_TOKENS = frozenset({
        'next', 'continue', 'proceed', 'forward', 'suivant', 'weiter',
        'nächste', 'avanti', 'siguiente', 'next step', 'continue to',
        'go to next', 'step 2', 'step 3', 'step 4',
    })
    # These words in the button label mean it's the final Submit — not a Next.
    _SUBMIT_TOKENS = frozenset({
        'submit', 'send', 'contact', 'get in touch', 'send message',
        'send inquiry', 'get quote', 'request', 'apply', 'register',
        'sign up', 'subscribe', 'book',
    })

    def _find_next_step_button(self):
        """
        Find a visible "Next / Continue" button that advances a multi-step form
        WITHOUT being the final Submit.

        Returns the WebElement or None.
        """
        try:
            candidates = self.driver.find_elements(
                By.CSS_SELECTOR,
                "button, input[type='button'], input[type='submit'], "
                "a[role='button'], [class*='next'], [class*='continue']"
            )
            for btn in candidates:
                try:
                    if not btn.is_displayed() or not btn.is_enabled():
                        continue
                    raw_text = (
                        btn.text or
                        btn.get_attribute('value') or
                        btn.get_attribute('aria-label') or
                        btn.get_attribute('title') or ''
                    ).lower().strip()
                    if not raw_text:
                        continue
                    # Must contain a next-step token
                    if not any(tok in raw_text for tok in self._NEXT_STEP_TOKENS):
                        continue
                    # Must NOT be the final submit
                    if any(tok in raw_text for tok in self._SUBMIT_TOKENS):
                        continue
                    return btn
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def _advance_multi_step_form(self):
        """
        If the form is a multi-step wizard, click each "Next" button, fill the
        newly revealed fields, and repeat until no Next button is found.

        This method is non-fatal: any failure inside a step is logged and the
        caller (process_page) continues to attempt the final Submit.
        """
        MAX_STEPS = 5   # guard against infinite loops on misbehaving forms
        for step_idx in range(MAX_STEPS):
            next_btn = self._find_next_step_button()
            if next_btn is None:
                break   # no more Next buttons — fall through to final Submit

            logger.info(f"Multi-step form: advancing to step {step_idx + 2}")
            try:
                # Scroll into view and click
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({behavior:'instant',block:'center'});",
                    next_btn
                )
                time.sleep(0.3)
                try:
                    next_btn.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", next_btn)

                # Wait for DOM to update (JS-driven step transitions)
                time.sleep(1.5)

                # Dismiss any alert that appeared
                try:
                    from selenium.webdriver.common.alert import Alert
                    Alert(self.driver).dismiss()
                except Exception:
                    pass

                # Re-detect form (may be re-rendered or the same element with new fields)
                fresh_form = self.form_detector.find_form(self.driver)
                if fresh_form:
                    self.form_element = fresh_form

                # Extract and fill newly visible fields
                try:
                    new_fields = self.field_extractor.extract_fields(self.form_element)
                    if new_fields:
                        self.form_filler.fill_form(new_fields)
                        self._ensure_checkboxes_ticked()
                        self._fix_inline_errors()
                        logger.debug(
                            f"Multi-step step {step_idx + 2}: filled {len(new_fields)} field(s)"
                        )
                except Exception as fill_err:
                    logger.warning(
                        f"Multi-step step {step_idx + 2} fill error: {fill_err}"
                    )
            except Exception as step_err:
                logger.warning(f"Multi-step step advance error: {step_err}")
                break

    # ── Inline validation error correction ────────────────────────────────────

    def _fix_inline_errors(self) -> int:
        """
        Scan the current form for fields marked as invalid (aria-invalid, .error,
        .is-invalid, etc.) and attempt to re-fill them with a corrected value.

        This catches sites that run JS validation on blur — e.g. format checks on
        phone numbers, required-field checks that fire immediately, or fields that
        reject our programmatically-set value until a real key event is fired.

        Returns the number of fields that were re-attempted.
        """
        try:
            # JS scans the form for invalid fields and returns structured info
            invalid_fields = self.driver.execute_script(
                """
                var root = arguments[0];
                var results = [];

                // Selector covers: HTML5 aria-invalid, Bootstrap .is-invalid,
                // WP Contact Form 7 .wpcf7-not-valid, generic .error wrappers.
                var ERROR_SELECTORS = [
                    'input[aria-invalid="true"]',
                    'textarea[aria-invalid="true"]',
                    'select[aria-invalid="true"]',
                    '.is-invalid',
                    '.wpcf7-not-valid',
                    '.field--error input',
                    '.field--error textarea',
                    '.field--error select',
                    '[class*="error"] input',
                    '[class*="error"] textarea',
                ];

                var seen = new Set();
                for (var s = 0; s < ERROR_SELECTORS.length; s++) {
                    var els;
                    try {
                        // Try inside the form first, then page-wide
                        els = root.querySelectorAll(ERROR_SELECTORS[s]);
                        if (!els.length) {
                            els = document.querySelectorAll(ERROR_SELECTORS[s]);
                        }
                    } catch(e) { continue; }

                    for (var i = 0; i < els.length; i++) {
                        var el = els[i];
                        var key = el.id || el.name || (el.type + '_' + i);
                        if (seen.has(key) || !el.offsetParent) continue;   // skip hidden
                        seen.add(key);

                        var errText = '';
                        // aria-describedby message
                        var descId = el.getAttribute('aria-describedby');
                        if (descId) {
                            var d = document.getElementById(descId);
                            if (d) errText += d.textContent + ' ';
                        }
                        // Sibling / parent error message
                        var sib = el.nextElementSibling;
                        if (sib) errText += sib.textContent + ' ';
                        var par = el.parentElement;
                        if (par && par.nextElementSibling) {
                            errText += par.nextElementSibling.textContent + ' ';
                        }

                        results.push({
                            id:      el.id || '',
                            name:    el.name || '',
                            type:    el.type || el.tagName.toLowerCase(),
                            tagName: el.tagName.toLowerCase(),
                            current: el.value || '',
                            error:   errText.trim().toLowerCase(),
                        });
                    }
                }
                return results;
                """,
                self.form_element,
            )
        except Exception as e:
            logger.debug(f"_fix_inline_errors JS scan failed: {e}")
            return 0

        if not invalid_fields:
            return 0

        fixed = 0
        for info in invalid_fields:
            try:
                # Locate the element
                el = None
                if info.get('id'):
                    els = self.driver.find_elements(By.ID, info['id'])
                    if els:
                        el = els[0]
                if el is None and info.get('name'):
                    els = self.driver.find_elements(By.NAME, info['name'])
                    if els:
                        el = els[0]
                if el is None:
                    continue

                if not el.is_displayed():
                    continue

                # Build a minimal FormField so ValueGenerator can generate a value
                mock = FormField(
                    element=el,
                    tag_name=info.get('tagName', 'input'),
                    field_type=info.get('type', 'text'),
                    name=info.get('name', ''),
                    id=info.get('id', ''),
                    placeholder='',
                    label='',
                    value='',
                    required=True,
                    options=[],
                    attributes={},
                )
                new_val = self.form_filler.value_generator.generate(mock)
                if new_val is None:
                    continue
                new_text = str(new_val).strip()
                if not new_text or new_text == info.get('current', ''):
                    continue

                # Re-fill via native setter + events (works with React/Vue/Angular)
                try:
                    self.driver.execute_script(
                        """
                        var el = arguments[0]; var v = arguments[1];
                        var isTA = el.tagName.toLowerCase() === 'textarea';
                        var proto = isTA
                            ? window.HTMLTextAreaElement.prototype
                            : window.HTMLInputElement.prototype;
                        var setter = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (setter && setter.set) setter.set.call(el, v);
                        else el.value = v;
                        ['input','change','blur'].forEach(function(n) {
                            el.dispatchEvent(new Event(n, {bubbles:true}));
                        });
                        el.removeAttribute('aria-invalid');
                        """,
                        el, new_text
                    )
                    logger.debug(
                        f"Inline error fix: '{info.get('name')}' "
                        f"re-filled with '{new_text[:40]}'"
                    )
                    fixed += 1
                except Exception as fill_err:
                    logger.debug(f"Re-fill failed for '{info.get('name')}': {fill_err}")
            except Exception:
                continue

        return fixed

    def _ensure_checkboxes_ticked(self):
        """
        Targeted checkbox safety-net: tick ONLY checkboxes that are:
          (a) HTML-required  (required / aria-required="true"), OR
          (b) Consent/terms-related (label text contains consent keywords).

        Deliberately does NOT tick every unchecked checkbox — that would
        accidentally subscribe users to newsletters, marketing lists, etc.
        The FormFiller._fill_checkbox() already handles individual fields;
        this pass catches checkboxes whose labels weren't discovered during
        the main fill (e.g. labels injected by JS after page load).
        """
        _CONSENT_TOKENS = (
            'terms', 'agree', 'accept', 'consent', 'privacy',
            'gdpr', 'condition', 'policy', 'acknowledge',
            'i accept', 'i agree', 'by submitting', 'by clicking',
            'read and accept', 'read our', 'bound by', 'legal',
            'age', '18', 'authorize', 'authorise',
        )
        # Any of these in the label means it's a marketing opt-in — never tick
        _OPTOUT_TOKENS = (
            'newsletter', 'marketing email', 'promotional', 'subscribe',
            'mailing list', 'email list', 'opt in', 'opt-in',
            'special offer', 'future offer', 'partner offer',
            'third party', 'third-party', 'receive updates',
            'commercial communication',
        )
        try:
            self.driver.execute_script(
                """
                var form = arguments[0];
                var consentTokens = arguments[1];
                var optoutTokens  = arguments[2];

                var checkboxes = form.querySelectorAll('input[type="checkbox"]');
                for (var i = 0; i < checkboxes.length; i++) {
                    var cb = checkboxes[i];
                    if (cb.checked) continue;   // already ticked — leave alone

                    // ── Collect surrounding label text ────────────────────────
                    var text = '';
                    if (cb.id) {
                        var lbl = document.querySelector('label[for="' + cb.id + '"]');
                        if (lbl) text += ' ' + lbl.textContent;
                    }
                    // next sibling span/label
                    var ns = cb.nextSibling;
                    for (var s = 0; s < 4 && ns; s++, ns = ns.nextSibling) {
                        if (ns.textContent) text += ' ' + ns.textContent;
                        if (ns.nodeType === 1) break;
                    }
                    // parent chain (up to 3 levels) — catches wrapped checkboxes
                    var p = cb.parentElement;
                    for (var j = 0; j < 3 && p; j++, p = p.parentElement) {
                        var tag = (p.tagName || '').toLowerCase();
                        if (tag === 'label' || tag === 'li' || tag === 'div' || tag === 'p') {
                            text += ' ' + (p.textContent || '');
                            break;
                        }
                    }
                    text = text.toLowerCase();

                    // ── Is it required by HTML? ───────────────────────────────
                    var isRequired = cb.required ||
                                     cb.getAttribute('aria-required') === 'true';

                    // ── Is it a marketing opt-in? (never tick) ───────────────
                    var isOptout = false;
                    for (var o = 0; o < optoutTokens.length; o++) {
                        if (text.indexOf(optoutTokens[o]) !== -1) {
                            isOptout = true; break;
                        }
                    }
                    if (isOptout) continue;

                    // ── Is it a consent/terms checkbox? ──────────────────────
                    var isConsent = false;
                    for (var c = 0; c < consentTokens.length; c++) {
                        if (text.indexOf(consentTokens[c]) !== -1) {
                            isConsent = true; break;
                        }
                    }

                    // Tick only if required OR consent — nothing else
                    if (isRequired || isConsent) {
                        cb.click();
                        cb.dispatchEvent(new Event('change', {bubbles: true}));
                    }
                }
                """,
                self.form_element,
                list(_CONSENT_TOKENS),
                list(_OPTOUT_TOKENS),
            )
            logger.debug("Checkbox consent-only safety-net pass complete")
        except Exception as e:
            logger.debug(f"Checkbox safety-net failed (non-fatal): {e}")
    
    def _submit_form(self) -> bool:
        """
        Submit the form.

        Before submitting, check if self.form_element is still a live DOM reference.
        React / Vue / Wix / Squarespace re-render the entire form after field fills,
        making the original WebElement reference stale.  We detect this and
        re-locate the form before attempting submission.
        """
        try:
            # ── Stale element check before submit ─────────────────────────────
            # Accessing any property on a stale WebElement throws
            # StaleElementReferenceException.  We use is_enabled() as a cheap probe.
            form_is_live = True
            try:
                self.form_element.is_enabled()
            except Exception:
                form_is_live = False

            if not form_is_live:
                logger.info("Form element went stale after fill — re-detecting form")
                fresh_form = self.form_detector.find_form(self.driver)
                if fresh_form:
                    self.form_element = fresh_form
                    logger.info("Fresh form reference obtained for submission")
                else:
                    # Form element is gone from DOM — could mean the AJAX submit
                    # already happened when we fired framework events during fill.
                    # Log as success signal and let the success detector decide.
                    logger.info(
                        "Form element gone after fill — AJAX auto-submit may have occurred"
                    )
                    self.result['form_submitted'] = True
                    self.result['final_url'] = self.driver.current_url
                    return True

            logger.info("Submitting form...")
            time.sleep(0.3)   # brief pause for any pending AJAX from fill events
            success = self.form_submitter.submit(self.form_element)
            try:
                self.result['inline_error_detected'] = self.form_submitter.has_inline_validation_error(self.driver)
            except Exception:
                self.result['inline_error_detected'] = False

            if success:
                logger.info("Form submitted successfully")
                self.result['final_url'] = self.driver.current_url
                return True
            else:
                logger.warning("Form submission failed")
                return False

        except Exception as e:
            logger.error(f"Error submitting form: {e}")
            return False
    
    def _detect_submission_success(self):
        """Detect if form submission was successful"""
        try:
            logger.info("Detecting submission success...")
            
            success, reason = self.success_detector.detect(
                self.driver,
                self.original_url,
                self.config.submission.success_detection_timeout,
                form_element=self.form_element,   # lets detector check if form disappeared
            )
            
            self.result['submission_success'] = success
            self.result['success_reason'] = reason
            self.result['success'] = success
            if success:
                self.result['failure_category'] = None
            else:
                text = (reason or '').lower()
                if 'captcha' in text or 'security check' in text or 'recaptcha' in text:
                    self.result['failure_category'] = 'captcha_unsolved'
                elif self.result.get('inline_error_detected'):
                    self.result['failure_category'] = 'validation_error'
                elif not self.result.get('form_submitted'):
                    self.result['failure_category'] = 'submit_not_triggered'
                else:
                    self.result['failure_category'] = self.result.get('failure_category') or 'submit_failed'
            
            logger.info(f"Submission {'successful' if success else 'failed'}: {reason}")
            
        except Exception as e:
            logger.error(f"Error detecting submission success: {e}")
            self._set_failure(f"Success detection failed: {e}", "detection_failed")
    
    def _log_result(self):
        """Log the processing result"""
        try:
            self.result_logger.log_submission(self.result)
            logger.debug(f"Result logged: {self.result['url']}")
        except Exception as e:
            logger.error(f"Error logging result: {e}")
    
    def cleanup(self):
        """Cleanup resources — driver is managed externally."""
        pass