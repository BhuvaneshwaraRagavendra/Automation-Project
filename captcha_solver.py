# captcha_solver.py
"""
CaptchaSolver — 2captcha integration for reCAPTCHA v2, hCaptcha, Cloudflare Turnstile.
Requires: pip install twocaptcha-python
"""
import logging
from typing import Optional, Dict, Any
from selenium.webdriver.common.by import By

logger = logging.getLogger(__name__)

TWOCAPTCHA_AVAILABLE = False
TwoCaptcha = None
for _import_path in ("twocaptcha", "TwoCaptcha.solver"):
    try:
        if _import_path == "twocaptcha":
            from twocaptcha import TwoCaptcha as _TwoCaptcha  # type: ignore
        else:
            from TwoCaptcha.solver import TwoCaptcha as _TwoCaptcha  # type: ignore
        TwoCaptcha = _TwoCaptcha
        TWOCAPTCHA_AVAILABLE = True
        logger.info(f"2captcha client import ready via '{_import_path}'")
        break
    except ImportError:
        continue
if not TWOCAPTCHA_AVAILABLE:
    logger.warning("2captcha client not installed. Run: pip install twocaptcha-python")


class CaptchaSolver:
    """Wraps 2captcha API for automated captcha resolution."""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.solver = TwoCaptcha(api_key) if (TWOCAPTCHA_AVAILABLE and api_key) else None
        self.last_detection: Dict[str, Any] = {
            "captcha_type": None,
            "sitekey_prefix": None,
            "selector": None,
        }

    # ----------------------------------------------------------
    # Public: detect type and solve
    # ----------------------------------------------------------

    def solve_any(self, driver, page_url: str) -> bool:
        """
        Detect captcha type and attempt to solve it.
        Returns True if token was successfully injected, False otherwise.
        """
        if not self.solver:
            logger.warning("2captcha solver not configured — skipping")
            return False

        detection = self._detect_captcha_context(driver)
        self.last_detection = detection
        captcha_type = detection.get("captcha_type")
        sitekey = detection.get("sitekey")
        selector = detection.get("selector")
        prefix = (sitekey[:12] + "...") if sitekey else None
        logger.info(
            f"Captcha detection: type={captcha_type or 'unknown'} selector={selector or '-'} sitekey={prefix or '-'}"
        )

        if captcha_type == "recaptcha_v2":
            return self.solve_recaptcha_v2(driver, page_url, sitekey=sitekey)
        if captcha_type == "hcaptcha":
            return self.solve_hcaptcha(driver, page_url, sitekey=sitekey)
        if captcha_type == "turnstile":
            return self.solve_turnstile(driver, page_url, sitekey=sitekey)

        logger.info("No recognized captcha type found by solver")
        return False

    # ----------------------------------------------------------
    # reCAPTCHA v2
    # ----------------------------------------------------------

    def solve_recaptcha_v2(self, driver, page_url: str, sitekey: Optional[str] = None) -> bool:
        # Try the canonical .g-recaptcha div first, then any [data-sitekey] element.
        # The fallback handles cases where the reCAPTCHA widget did not render visually
        # (reCAPTCHA JS detected automation and skipped injecting the iframe) but the
        # original <div data-sitekey="..."> is still present in the HTML.
        # 2captcha's API only needs the sitekey + URL — it does NOT require the widget
        # to be rendered in our browser.
        sitekey = sitekey or self._sitekey(driver, ".g-recaptcha") or self._sitekey(driver, "[data-sitekey]")
        if not sitekey:
            logger.error("reCAPTCHA v2: could not find data-sitekey on page")
            return False
        logger.info(f"Solving reCAPTCHA v2 via 2captcha (sitekey={sitekey[:20]}…)")
        try:
            result = self.solver.recaptcha(sitekey=sitekey, url=page_url)
            token = result.get('code') if isinstance(result, dict) else str(result)
            if not token:
                return False
            return self._inject_recaptcha(driver, token, sitekey)
        except Exception as e:
            logger.error(f"reCAPTCHA v2 solve error: {e}")
            return False

    # ----------------------------------------------------------
    # hCaptcha
    # ----------------------------------------------------------

    def solve_hcaptcha(self, driver, page_url: str, sitekey: Optional[str] = None) -> bool:
        sitekey = sitekey or self._sitekey(driver, ".h-captcha") or self._sitekey(driver, "[data-sitekey]")
        if not sitekey:
            logger.error("hCaptcha: could not find data-sitekey")
            return False
        logger.info(f"Solving hCaptcha sitekey={sitekey[:20]}...")
        try:
            result = self.solver.hcaptcha(sitekey=sitekey, url=page_url)
            token = result.get('code') if isinstance(result, dict) else str(result)
            if not token:
                return False
            driver.execute_script(
                "var el=document.querySelector('[name=\"h-captcha-response\"]');"
                "if(el){el.style.display='block';el.value=arguments[0];}",
                token
            )
            logger.info(
                f"hCaptcha token injected (sitekey={sitekey[:12]}..., field=h-captcha-response)"
            )
            return True
        except Exception as e:
            logger.error(f"hCaptcha solve error: {e}")
            return False

    # ----------------------------------------------------------
    # Cloudflare Turnstile
    # ----------------------------------------------------------

    def solve_turnstile(self, driver, page_url: str, sitekey: Optional[str] = None) -> bool:
        sitekey = sitekey or self._sitekey(driver, ".cf-turnstile") or self._sitekey(driver, "[data-sitekey]")
        if not sitekey:
            logger.error("Turnstile: could not find data-sitekey")
            return False
        logger.info(f"Solving Cloudflare Turnstile sitekey={sitekey[:20]}...")
        try:
            result = self.solver.turnstile(sitekey=sitekey, url=page_url)
            token = result.get('code') if isinstance(result, dict) else str(result)
            if not token:
                return False
            driver.execute_script(
                "var el=document.querySelector('[name=\"cf-turnstile-response\"]');"
                "if(el){el.style.display='block';el.value=arguments[0];}",
                token
            )
            logger.info(
                f"Turnstile token injected (sitekey={sitekey[:12]}..., field=cf-turnstile-response)"
            )
            return True
        except Exception as e:
            logger.error(f"Turnstile solve error: {e}")
            return False

    # ----------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------

    def _detect(self, driver, css: str) -> bool:
        try:
            return bool(driver.find_elements(By.CSS_SELECTOR, css))
        except Exception:
            return False

    def _sitekey(self, driver, css: str) -> Optional[str]:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, css):
                key = el.get_attribute("data-sitekey")
                if key and key.strip():
                    return key.strip()
        except Exception:
            pass
        return None

    def _detect_captcha_context(self, driver) -> Dict[str, Any]:
        checks = [
            ("recaptcha_v2", ".g-recaptcha, iframe[src*='recaptcha']"),
            ("hcaptcha", ".h-captcha, iframe[src*='hcaptcha']"),
            ("turnstile", ".cf-turnstile, iframe[src*='challenges.cloudflare'], iframe[src*='turnstile']"),
        ]
        for ctype, selector in checks:
            if self._detect(driver, selector):
                sitekey = self._sitekey(driver, selector) or self._sitekey(driver, "[data-sitekey]")
                return {"captcha_type": ctype, "selector": selector, "sitekey": sitekey}

        generic_sitekey = self._sitekey(driver, "[data-sitekey]")
        if generic_sitekey:
            return {
                "captcha_type": "recaptcha_v2",
                "selector": "[data-sitekey]",
                "sitekey": generic_sitekey,
            }
        return {"captcha_type": None, "selector": None, "sitekey": None}

    def _inject_recaptcha(self, driver, token: str, sitekey: Optional[str] = None) -> bool:
        """Inject solved token into g-recaptcha-response and fire the widget callback."""
        try:
            driver.execute_script(
                "var r=document.getElementById('g-recaptcha-response');"
                "if(r){r.style.display='block';r.innerHTML=arguments[0];}",
                token
            )
            # Fire the widget's data-callback if defined
            driver.execute_script(
                """
                try {
                    var w = document.querySelector('.g-recaptcha');
                    if (w) {
                        var cb = w.getAttribute('data-callback');
                        if (cb && window[cb]) { window[cb](arguments[0]); }
                    }
                } catch(e) {}
                """,
                token
            )
            prefix = (sitekey[:12] + "...") if sitekey else "-"
            logger.info(f"reCAPTCHA token injected (sitekey={prefix}, field=g-recaptcha-response)")
            return True
        except Exception as e:
            logger.error(f"reCAPTCHA token injection failed: {e}")
            return False
