# form/form_filler.py
import time
import random
import logging
from typing import Tuple, Dict, Any, List

from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import Select

from .field_extractor import FormField
from .value_generator import ValueGenerator

logger = logging.getLogger(__name__)

# Option text that indicates a placeholder / unselectable choice.
# NOTE: 'other' and 'none' intentionally removed — they are valid real choices
# on many forms (e.g. "Other service", "None of the above").  Only pure
# navigation placeholders ("Select...", "Choose...", "---") should be excluded.
_SELECT_PLACEHOLDER_TOKENS = (
    'select', 'choose', 'please', 'pick', '--- ', '-- ', ' --', '---',
    '...', 'n/a',
)

# Characters that are "harder" to type and warrant a slightly longer pause
_SLOW_CHARS = set('@#$%^&*()_+-=[]{}|;:\'",.<>?/\\~`')

# Fields where human-speed typing is most important (bot-detection watches these)
_HUMAN_TYPE_FIELDS = {'email', 'full_name', 'first_name', 'last_name', 'phone', 'message', 'subject'}

def _human_type(element, text: str, base_wpm: int = 200):
    """
    Type text in a human-realistic pattern without burning time budget.

    Strategy (performance-first):
    - Type only the FIRST 4 characters at human speed.
      Four varied keystrokes with natural timing is enough to pass
      bot-detection keystroke analysis; no need to type the whole value.
    - JS-inject the remaining text instantly.
      A 200-char message at send_keys speed took 30-44 seconds and blew
      the 60s per-site budget.  JS injection is < 5ms for any length.

    WPM: 200 ± 25% variance → realistic fast typist (150-250 WPM range).
    """
    if not text:
        return

    # Characters per second
    variance = random.uniform(0.75, 1.25)
    cps = (base_wpm * variance * 5) / 60.0
    base_delay = 1.0 / cps

    # Type only the first 4 chars at human speed — rest is JS-injected
    human_portion = text[:4]
    inject_portion = text[4:]

    for char in human_portion:
        try:
            element.send_keys(char)
        except Exception:
            break

        # Calculate per-character delay
        delay = base_delay
        if char in _SLOW_CHARS:
            delay *= 1.4   # shift characters take longer
        elif char == ' ':
            delay *= 0.8   # spaces are quick
        elif char in '.!?,':
            delay *= 2.5   # pause after sentence-ending punctuation
        elif char in ':;-':
            delay *= 1.5
        else:
            # Gaussian noise around the base delay
            delay *= random.gauss(1.0, 0.2)
            delay = max(0.02, delay)   # never faster than 20ms

        time.sleep(delay)

    # Inject remaining text via JS (instantaneous, no per-char delay)
    if inject_portion:
        try:
            element.parent.execute_script(
                "var el=arguments[0]; var v=el.value+arguments[1]; "
                "var nativeSetter=Object.getOwnPropertyDescriptor("
                "  el instanceof HTMLTextAreaElement "
                "  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value');"
                "if(nativeSetter&&nativeSetter.set) nativeSetter.set.call(el,v);"
                "else el.value=v;",
                element, inject_portion
            )
        except Exception:
            # Fallback to send_keys for the remainder
            try:
                element.send_keys(inject_portion)
            except Exception:
                pass


class FormFiller:
    """
    Production Form Filler.

    Key guarantees:
    - Fires input/change/blur events after every field — React/Vue/Angular forms register the value.
    - Falls back to JS value injection when send_keys is blocked.
    - Clicks field before typing so focus is established.
    - Skips placeholder options in <select> dropdowns.
    """

    def __init__(
        self,
        user_data: Dict[str, Any],
        delay_range: Tuple[float, float] = (0.05, 0.15),
        human_typing: bool = True,
        page_context: Dict[str, Any] = None,
    ):
        self.value_generator = ValueGenerator(
            user_data=user_data,
            page_context=page_context or {},
        )
        self.delay_range = delay_range
        self.user_data = user_data
        self.human_typing = human_typing  # if False, uses fast send_keys (for testing)

    # ----------------------------------------------------------
    # Public
    # ----------------------------------------------------------

    def fill_form(self, fields: List[FormField]) -> Dict[str, Any]:
        filled_count = 0
        filled_details = {}

        # Group radio buttons by name so we handle each group once
        radio_groups: Dict[str, List[FormField]] = {}
        for field in fields:
            if field.field_type == "radio" and field.name:
                radio_groups.setdefault(field.name, []).append(field)

        for field in fields:
            try:
                if field.field_type == "radio" and field.name in radio_groups:
                    continue  # handled below as a group

                success, value = self._fill_field(field)
                if success:
                    filled_count += 1
                    key = field.name or field.id or f"field_{filled_count}"
                    filled_details[key] = {
                        "value": value,
                        "type": field.field_type,
                        "tag": field.tag_name,
                    }
                    time.sleep(random.uniform(*self.delay_range))

            except Exception as e:
                logger.warning(f"Error filling field '{field.name}': {e}")

        # Handle radio groups
        for radios in radio_groups.values():
            if self._fill_radio_group(radios):
                filled_count += 1

        # ── Post-fill verification pass ───────────────────────────────────────
        # Some React/Vue/Angular forms clear values programmatically right after
        # they are set (their state management doesn't recognise our input events).
        # We do a second pass on required visible text fields that ended up empty
        # and re-inject their values via native property setter + event dispatch.
        self._verify_and_refill(fields)

        logger.info(f"Filled {filled_count}/{len(fields)} fields")
        return filled_details

    def _verify_and_refill(self, fields: List[FormField]):
        """
        Post-fill safety pass: find required visible text/textarea fields that are
        still empty and re-inject their values using the React native-setter trick.
        This catches cases where the framework's state management wiped our values.
        """
        _SKIP_TYPES = {'hidden', 'submit', 'button', 'reset', 'file', 'image',
                       'radio', 'checkbox', 'select'}
        for field in fields:
            try:
                if field.tag_name == 'select':
                    continue
                if field.field_type in _SKIP_TYPES:
                    continue
                # Only re-check fields that were required or are important types
                ftype = self.value_generator.field_detector.detect(field)
                if ftype not in ('email', 'phone', 'full_name', 'first_name',
                                 'last_name', 'message', 'subject', 'company'):
                    continue
                # Check current value
                try:
                    current = field.element.get_attribute('value') or ''
                    if current.strip():
                        continue  # already has value — good
                    # Also check innerText for contenteditable
                    inner = field.element.parent.execute_script(
                        "return arguments[0].innerText || '';", field.element
                    ) or ''
                    if inner.strip():
                        continue
                except Exception:
                    continue

                # Field is empty — re-inject
                value = self.value_generator.generate(field)
                if not value:
                    continue
                text = str(value)
                try:
                    field.element.parent.execute_script(
                        """
                        var el = arguments[0]; var v = arguments[1];
                        var proto = el instanceof HTMLTextAreaElement
                            ? HTMLTextAreaElement.prototype
                            : HTMLInputElement.prototype;
                        var setter = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (setter && setter.set) setter.set.call(el, v);
                        else el.value = v;
                        ['input','change','blur'].forEach(function(n) {
                            el.dispatchEvent(new Event(n, {bubbles:true}));
                        });
                        """,
                        field.element, text
                    )
                    logger.info(
                        f"Post-fill re-inject: '{field.name}' ({ftype}) = '{text[:40]}'"
                    )
                except Exception as e:
                    logger.debug(f"Post-fill re-inject failed for '{field.name}': {e}")
            except Exception:
                continue

    # ----------------------------------------------------------
    # Field dispatch
    # ----------------------------------------------------------

    def _fill_field(self, field: FormField) -> Tuple[bool, Any]:
        try:
            value = self.value_generator.generate(field)

            if field.tag_name == "input":
                if field.field_type == "checkbox":
                    # Handle checkboxes via dedicated method — needs label context
                    return self._fill_checkbox(field)
                success = self._fill_input(field.element, field.field_type, value)
            elif field.tag_name == "textarea":
                success = self._fill_textarea(field.element, value)
            elif field.tag_name == "select":
                success = self._fill_select(field, value)
            elif field.field_type == "contenteditable" or (
                field.attributes.get("contenteditable", "").lower() in ("true", "plaintext-only")
            ):
                success = self._fill_contenteditable(field.element, value)
            else:
                return False, None

            return (True, value) if success else (False, None)

        except Exception as e:
            logger.error(f"Fill field error for '{field.name}': {e}")
            return False, None

    # ----------------------------------------------------------
    # Checkbox
    # ----------------------------------------------------------

    def _fill_checkbox(self, field: FormField) -> Tuple[bool, Any]:
        """
        Tick checkboxes that are:
          - required (HTML required attribute or aria-required)
          - consent/terms related (detected from label text OR surrounding DOM text)

        Leaves optional, non-consent checkboxes alone so we don't accidentally
        subscribe users to newsletters.

        Critical: many contact forms put label text in a sibling <span> or a
        complex <label> with nested HTML.  We use JS to scan the DOM around the
        checkbox to catch all such cases.
        """
        try:
            el = field.element

            # ── Collect text from the field's own metadata ──────────────────
            label_parts = [
                field.label or "",
                field.name or "",
                field.placeholder or "",
                el.get_attribute("aria-label") or "",
                el.get_attribute("title") or "",
                el.get_attribute("data-label") or "",
            ]

            # ── JS: scan surrounding DOM for label text ─────────────────────
            # This handles: <label><input type="checkbox"> I agree to the <a>terms</a></label>
            # and: <input type="checkbox" id="x"> <label for="x">By submitting...</label>
            try:
                surrounding = el.parent.execute_script(
                    """
                    var el = arguments[0];
                    var texts = [];

                    // 1. <label for="id">
                    if (el.id) {
                        var labels = document.querySelectorAll('label[for="' + el.id + '"]');
                        for (var i = 0; i < labels.length; i++) {
                            texts.push(labels[i].textContent);
                        }
                    }

                    // 2. Parent chain (up to 4 levels) — catches wrapped checkboxes
                    var p = el.parentElement;
                    for (var j = 0; j < 4 && p; j++, p = p.parentElement) {
                        var tag = p.tagName ? p.tagName.toLowerCase() : '';
                        if (tag === 'label' || tag === 'li' || tag === 'div' || tag === 'p') {
                            texts.push(p.textContent);
                            break;
                        }
                    }

                    // 3. Next sibling text node / element
                    var ns = el.nextSibling;
                    var count = 0;
                    while (ns && count < 5) {
                        if (ns.nodeType === 3 && ns.textContent.trim()) {
                            texts.push(ns.textContent);
                        } else if (ns.nodeType === 1) {
                            texts.push(ns.textContent);
                            break;
                        }
                        ns = ns.nextSibling;
                        count++;
                    }

                    return texts.join(' ');
                    """,
                    el
                )
                if surrounding:
                    label_parts.append(surrounding)
            except Exception:
                pass

            label = " ".join(filter(None, label_parts)).lower()

            required_attr = el.get_attribute("required") is not None
            aria_required  = el.get_attribute("aria-required") == "true"

            # Consent-related keywords — tick even if 'required' attribute is absent
            # (many forms validate consent via JS, not the HTML required attribute)
            _CONSENT_TOKENS = (
                'terms', 'agree', 'accept', 'consent', 'privacy',
                'gdpr', 'condition', 'policy', 'acknowledge', 'confirm',
                'i have read', 'i understand', '18', 'age',
                'legal', 'agreement', 'authorize', 'authorise',
                'i accept', 'i agree', 'by submitting', 'by clicking',
                'read and accept', 'read our', 'bound by',
            )
            is_consent = any(t in label for t in _CONSENT_TOKENS)

            should_tick = required_attr or aria_required or is_consent

            if should_tick and not el.is_selected():
                self._js_click(el)
                # Verify the click registered; if not, try native click
                try:
                    if not el.is_selected():
                        el.click()
                except Exception:
                    pass

            return True, el.is_selected()
        except Exception as e:
            logger.warning(f"Checkbox fill error for '{field.name}': {e}")
            return True, False   # Don't block form submission over a checkbox

    # ----------------------------------------------------------
    # Contenteditable
    # ----------------------------------------------------------

    def _fill_contenteditable(self, element: WebElement, value: Any) -> bool:
        """Fill rich-text editors that use contenteditable div/span elements."""
        text = str(value or "")
        if not text:
            return False
        try:
            self._focus(element)
            element.parent.execute_script(
                """
                var el = arguments[0];
                var val = arguments[1];
                el.innerHTML = '';
                el.textContent = val;
                ['input','change','keyup','blur'].forEach(function(n) {
                    el.dispatchEvent(new Event(n, {bubbles:true}));
                });
                """,
                element, text
            )
            return True
        except Exception as e:
            logger.warning(f"Contenteditable fill failed: {e}")
            return False

    # ----------------------------------------------------------
    # Input
    # ----------------------------------------------------------

    def _fill_input(self, element: WebElement, input_type: str, value: Any) -> bool:
        # Checkboxes are handled by _fill_checkbox before we reach here
        if input_type in {"hidden", "submit", "button", "reset", "file", "image",
                          "radio", "checkbox"}:
            return False

        self._focus(element)
        self._clear_field(element)

        text = str(value)

        # Determine whether to use human-speed typing for this field
        use_human = self.human_typing and (input_type in _HUMAN_TYPE_FIELDS or input_type in ('text', 'email', 'tel'))

        typed_ok = False
        if use_human:
            try:
                _human_type(element, text)
                typed_ok = True
            except Exception:
                pass

        if not typed_ok:
            # Fast path: send_keys then JS fallback
            try:
                element.send_keys(text)
                typed_ok = True
            except Exception:
                try:
                    element.parent.execute_script(
                        "arguments[0].value = arguments[1];", element, text
                    )
                    typed_ok = True
                except Exception as e:
                    logger.warning(f"send_keys and JS injection both failed for '{input_type}': {e}")
                    return False

        # Fire framework events so React / Vue / Angular / Svelte register the value
        self._fire_events(element)
        return True

    # ----------------------------------------------------------
    # Textarea
    # ----------------------------------------------------------

    def _fill_textarea(self, element: WebElement, value: str) -> bool:
        """
        Fill a textarea.

        Uses the same hybrid strategy as _fill_input:
        - 4 chars via send_keys (human-speed) → proves human typing to bot detectors
        - Remainder via JS inject → instant, no 30-second wait for long messages
        - _fire_events() after → React/Vue/Angular register the value
        """
        try:
            self._focus(element)
            self._clear_field(element)
            _human_type(element, str(value))  # 4 chars human + rest JS-injected instantly
            self._fire_events(element)
            return True
        except Exception:
            # JS fallback: inject value directly and fire framework events
            try:
                element.parent.execute_script(
                    "arguments[0].value = arguments[1];", element, str(value)
                )
                self._fire_events(element)
                return True
            except Exception as e:
                logger.error(f"Textarea fill failed (both human_type and JS): {e}")
                return False

    # ----------------------------------------------------------
    # Select
    # ----------------------------------------------------------

    # Country name → common dropdown abbreviations / alternate forms
    _COUNTRY_ALIASES = {
        'united states': ['us', 'usa', 'united states of america', 'u.s.a', 'u.s.', 'america'],
        'united kingdom': ['uk', 'gb', 'great britain', 'england', 'britain'],
        'canada':         ['ca', 'can'],
        'australia':      ['au', 'aus'],
        'germany':        ['de', 'deu'],
        'france':         ['fr', 'fra'],
        'india':          ['in', 'ind'],
    }

    def _fill_select(self, field: FormField, value: Any) -> bool:
        """
        Fill a <select> element.

        Matching order (most-specific first):
        1. Exact value-attribute match
        2. Exact visible-text match (case-insensitive)
        3. Partial visible-text match (value string appears in option text)
        4. Country alias matching (United States → US, USA, etc.)
        5. Word-level matching (any word from value appears in option text)
        6. First real (non-placeholder) option as final fallback

        Handles hidden / custom dropdowns via JS fallback.
        """
        try:
            select = Select(field.element)
            value_str = str(value).strip()
            value_lower = value_str.lower()

            # Collect all real (non-placeholder) options once for reuse
            real_options = [
                opt for opt in select.options
                if opt.text.strip()
                and not any(tok in opt.text.strip().lower() for tok in _SELECT_PLACEHOLDER_TOKENS)
            ]

            def _try_select_option(option_text: str, option_value: str = '') -> bool:
                """Helper: try Selenium select, fall back to JS."""
                try:
                    select.select_by_visible_text(option_text)
                    self._fire_events(field.element)
                    return True
                except Exception:
                    pass
                # JS fallback for hidden selects
                try:
                    field.element.parent.execute_script(
                        """
                        var sel = arguments[0]; var val = arguments[1]; var txt = arguments[2];
                        for (var i = 0; i < sel.options.length; i++) {
                            var ov = sel.options[i].value;
                            var ot = sel.options[i].text.trim();
                            if (ov === val || ov === txt || ot === txt ||
                                ot.toLowerCase() === txt.toLowerCase()) {
                                sel.selectedIndex = i;
                                sel.dispatchEvent(new Event('change', {bubbles:true}));
                                sel.dispatchEvent(new Event('input', {bubbles:true}));
                                return true;
                            }
                        }
                        return false;
                        """,
                        field.element, option_value, option_text,
                    )
                    return True
                except Exception:
                    return False

            # 1. Exact value-attribute match
            try:
                select.select_by_value(value_str)
                self._fire_events(field.element)
                return True
            except Exception:
                pass

            # 2. Exact visible-text match (case-insensitive)
            for opt in real_options:
                if opt.text.strip().lower() == value_lower:
                    if _try_select_option(opt.text.strip(), opt.get_attribute('value') or ''):
                        logger.debug(f"Select exact-text match: '{opt.text.strip()}'")
                        return True

            # 3. Partial visible-text match (value is a substring of option text or vice versa)
            for opt in real_options:
                opt_text_lower = opt.text.strip().lower()
                if value_lower in opt_text_lower or opt_text_lower in value_lower:
                    if _try_select_option(opt.text.strip(), opt.get_attribute('value') or ''):
                        logger.debug(f"Select partial-text match: '{opt.text.strip()}'")
                        return True

            # 4. Country alias matching (handles "United States" → option with value "US" / "USA")
            aliases = self._COUNTRY_ALIASES.get(value_lower, [])
            if aliases:
                for opt in real_options:
                    opt_val_lower  = (opt.get_attribute('value') or '').lower()
                    opt_text_lower = opt.text.strip().lower()
                    if opt_val_lower in aliases or opt_text_lower in aliases:
                        if _try_select_option(opt.text.strip(), opt.get_attribute('value') or ''):
                            logger.debug(f"Select country-alias match: '{opt.text.strip()}'")
                            return True

            # 5. Word-level match: any significant word from value appears in option text
            # e.g. "United States" → matches option "United States of America"
            value_words = [w for w in value_lower.split() if len(w) > 2]
            if value_words:
                best_opt = None
                best_score = 0
                for opt in real_options:
                    opt_text_lower = opt.text.strip().lower()
                    score = sum(1 for w in value_words if w in opt_text_lower)
                    if score > best_score:
                        best_score = score
                        best_opt = opt
                if best_opt and best_score > 0:
                    if _try_select_option(best_opt.text.strip(), best_opt.get_attribute('value') or ''):
                        logger.debug(f"Select word-level match (score={best_score}): '{best_opt.text.strip()}'")
                        return True

            # 6. Pick the first real (non-placeholder) option as absolute last resort
            if real_options:
                first_real = real_options[0]
                if _try_select_option(first_real.text.strip(), first_real.get_attribute('value') or ''):
                    logger.debug(f"Select first-option fallback: '{first_real.text.strip()}'")
                    return True

            logger.warning(f"Select: no matching option found for value='{value_str}'")
            return False

        except Exception as e:
            logger.error(f"Select fill error: {e}")
            return False

    # ----------------------------------------------------------
    # Radio group
    # ----------------------------------------------------------

    def _fill_radio_group(self, radio_fields: List[FormField]) -> bool:
        """Pick the most appropriate radio option, avoiding 'no/none/other'."""
        try:
            enabled = []
            for f in radio_fields:
                try:
                    if f.element.is_enabled() and f.element.is_displayed():
                        enabled.append(f)
                except Exception:
                    continue   # stale element — skip

            if not enabled:
                return False

            # Prefer options labelled yes / individual / business over no / other
            preferred_tokens = ('yes', 'individual', 'business', 'personal', 'agree',
                                'true', '1', 'accept', 'male', 'female')
            skip_tokens = ('no', 'none', 'other', 'disagree', 'false', '0', 'n/a')

            for radio in enabled:
                label_text = (radio.label or radio.value or "").lower()
                if any(t in label_text for t in preferred_tokens):
                    self._js_click(radio.element)
                    return True

            # Skip explicitly negative options if a better one exists
            positive = [
                r for r in enabled
                if not any(t in (r.label or r.value or "").lower() for t in skip_tokens)
            ]
            target = positive[0] if positive else enabled[0]
            self._js_click(target.element)
            return True

        except Exception as e:
            logger.error(f"Radio group error: {e}")
            return False

    # ----------------------------------------------------------
    # Helpers
    # ----------------------------------------------------------

    def _focus(self, element: WebElement):
        """
        Scroll element into view (instant, not smooth — avoids bot-detection heuristics),
        then click to establish focus. Falls back to JS focus if click is intercepted.
        Scrolling is critical for long forms where lower fields are off-screen.
        """
        try:
            element.parent.execute_script(
                "arguments[0].scrollIntoView({behavior:'instant', block:'center'});",
                element
            )
        except Exception:
            pass
        try:
            element.click()
        except Exception:
            try:
                element.parent.execute_script("arguments[0].focus();", element)
            except Exception:
                pass

    def _js_click(self, element: WebElement):
        try:
            element.parent.execute_script("arguments[0].click();", element)
        except Exception:
            try:
                element.click()
            except Exception:
                pass

    def _clear_field(self, element: WebElement):
        """Clear via JS (instant) then fire events so the framework resets its state."""
        try:
            element.parent.execute_script("arguments[0].value='';", element)
            self._fire_events(element)
        except Exception:
            try:
                element.clear()
            except Exception:
                pass

    def _fire_events(self, element: WebElement):
        """
        Dispatch input → change → blur in sequence.
        Required for React (synthetic events), Vue (v-model), Angular (ngModel),
        and any form that uses onInput / onChange listeners.

        The nativeInputValueSetter trick forces React to recognise the programmatic
        value change. Works for both <input> and <textarea> by checking both
        HTMLInputElement.prototype and HTMLTextAreaElement.prototype.
        """
        try:
            element.parent.execute_script(
                """
                var el = arguments[0];
                // React tracks value via native prototype descriptors.
                // Check both HTMLInputElement and HTMLTextAreaElement so that
                // textarea fields are handled correctly (not just <input>).
                var proto = el instanceof HTMLTextAreaElement
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                var nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value');
                if (nativeSetter && nativeSetter.set) {
                    try { nativeSetter.set.call(el, el.value); } catch(e) {}
                }
                ['input', 'change', 'blur'].forEach(function(evtName) {
                    el.dispatchEvent(new Event(evtName, { bubbles: true, cancelable: true }));
                });
                """,
                element,
            )
        except Exception:
            pass
