# form/field_extractor.py
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import Select
from typing import List, Dict, Any
import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

@dataclass
class FormField:
    """Represents a form field with all its properties"""
    element: WebElement
    tag_name: str
    field_type: str
    name: str
    id: str
    placeholder: str
    label: str
    value: str
    required: bool
    options: List[str]
    attributes: Dict[str, str]
    autocomplete: str = ''     # HTML autocomplete attribute — highly reliable type hint
    select_element: Any = None

class FieldExtractor:
    """Extracts all fields from a form"""
    
    def __init__(self):
        self.field_selectors = [
            "input:not([type='hidden']):not([type='submit']):not([type='button']):not([type='reset'])",
            "textarea",
            "select",
            "[contenteditable='true'], [contenteditable='plaintext-only']",
        ]
    
    def extract_fields(self, form: WebElement) -> List[FormField]:
        """
        Extract all fillable fields from a form.

        Deduplication rules:
        - Fields with the same `name` attribute AND the same type are only
          extracted once (prevents double-filling email, phone, etc. when a
          plugin renders hidden duplicates alongside visible ones).
        - Radio buttons are exempt from deduplication — all options in a group
          need to be present so FormFiller can pick the best one.
        """
        fields = []
        seen_names: set = set()   # tracks (name, type) to dedup non-radio fields

        for selector in self.field_selectors:
            is_select_selector = selector == "select"
            try:
                elements = form.find_elements(By.CSS_SELECTOR, selector)
                for element in elements:
                    try:
                        # <select> elements: many custom dropdown widgets (Jotform, Gravity Forms
                        # custom styling, etc.) replace the native <select> with a stylised div
                        # and set display:none on the native element. is_displayed() returns False
                        # even though the select IS the data-backing element and CAN be filled via
                        # JavaScript. We therefore accept select elements that are only enabled
                        # (not disabled by the form author), regardless of display state.
                        if is_select_selector:
                            if not element.is_enabled():
                                continue
                        else:
                            if not (element.is_displayed() and element.is_enabled()):
                                continue
                        field = self._extract_field_info(element)
                        if not field:
                            continue

                        # Dedup non-radio fields by (name, type)
                        if field.field_type != "radio" and field.name:
                            key = (field.name.lower(), field.field_type.lower())
                            if key in seen_names:
                                logger.debug(f"Skipping duplicate field: name='{field.name}' type='{field.field_type}'")
                                continue
                            seen_names.add(key)

                        fields.append(field)
                    except Exception:
                        continue   # stale element
            except Exception as e:
                logger.warning(f"Error extracting fields with selector {selector}: {e}")

        # NOTE: Radio buttons are already captured by the first selector above
        # ("input:not([type='hidden']):not([type='submit'])...").
        # A second explicit extraction loop was here before but caused every
        # radio button to appear TWICE in the fields list, which broke the
        # radio-group deduplication logic in FormFiller. Removed.

        logger.info(f"Extracted {len(fields)} form fields")
        return fields
    
    def _extract_field_info(self, element: WebElement) -> Optional[FormField]:
        """Extract information from a form element"""
        try:
            tag_name = element.tag_name.lower()
            is_contenteditable = (element.get_attribute('contenteditable') or '').lower() in ('true', 'plaintext-only')
            field_type = element.get_attribute('type') or ('contenteditable' if is_contenteditable else tag_name)

            # Get basic attributes
            name        = element.get_attribute('name') or ''
            field_id    = element.get_attribute('id') or ''
            placeholder = element.get_attribute('placeholder') or ''
            value       = element.get_attribute('value') or ''
            required    = (
                element.get_attribute('required') is not None
                or (element.get_attribute('aria-required') or '').lower() == 'true'
            )

            # Autocomplete — one of the most reliable field-type signals.
            # Standard values: "given-name", "family-name", "email", "tel",
            # "organization", "street-address", "postal-code", "country-name", etc.
            autocomplete = (element.get_attribute('autocomplete') or '').lower().strip()
            if autocomplete in ('on', 'off'):
                autocomplete = ''  # generic flags carry no semantic meaning

            # aria-label takes priority for label text — no DOM traversal needed
            aria_label = element.get_attribute('aria-label') or ''
            # data-label / data-placeholder / title as additional label sources
            data_label  = element.get_attribute('data-label') or ''
            title_attr  = element.get_attribute('title') or ''

            # Build label: prefer aria-label, then data-label, then DOM lookup,
            # then title attribute as last resort
            label_text = (
                aria_label or
                data_label or
                self._get_label_text(element, field_id, name) or
                title_attr
            )

            # Get options for select elements
            options = []
            select_element = None
            if tag_name == 'select':
                try:
                    select_element = Select(element)
                    options = [
                        option.text.strip()
                        for option in select_element.options
                        if option.text.strip()
                    ]
                except Exception:
                    pass

            # Lightweight attribute dict (outerHTML parse catches everything else)
            attributes = {}
            try:
                import re as _re
                outer_html = element.get_attribute('outerHTML') or ''
                attributes = dict(_re.findall(r'(\w[\w-]*)="([^"]*)"', outer_html))
            except Exception:
                pass

            return FormField(
                element=element,
                tag_name=tag_name,
                field_type=field_type,
                name=name,
                id=field_id,
                placeholder=placeholder,
                label=label_text,
                value=value,
                required=required,
                options=options,
                attributes=attributes,
                autocomplete=autocomplete,
                select_element=select_element,
            )
            
        except Exception as e:
            logger.warning(f"Error extracting field info: {e}")
            return None
    
    def _get_label_text(self, element: WebElement, element_id: str, element_name: str) -> str:
        """
        Get label text for a form field using a single efficient JS call that
        checks all common label patterns in priority order:

        1. <label for="id">
        2. <label for="name">
        3. Wrapping <label> element (parent chain up to 4 levels)
        4. aria-labelledby referenced element
        5. Preceding sibling <label>
        6. <fieldset><legend> (for grouped fields)
        7. Adjacent <span>/<div>/<p> with label-like class
        8. Nearest short container text (floating label pattern)

        Single JS call avoids 6-8 XPath round-trips per field (was taking 2-4s/form).
        """
        try:
            result = element.parent.execute_script(
                """
                var el = arguments[0];
                var eid = arguments[1];
                var ename = arguments[2];

                // 1. <label for="id">
                if (eid) {
                    var lbl = document.querySelector('label[for="' + eid + '"]');
                    if (lbl && lbl.textContent.trim()) return lbl.textContent.trim();
                }

                // 2. <label for="name">
                if (ename) {
                    var lbl2 = document.querySelector('label[for="' + ename + '"]');
                    if (lbl2 && lbl2.textContent.trim()) return lbl2.textContent.trim();
                }

                // 3. Wrapping <label> (parent chain)
                var p = el.parentElement;
                for (var i = 0; i < 5 && p; i++, p = p.parentElement) {
                    if (p.tagName && p.tagName.toLowerCase() === 'label') {
                        var t = p.textContent.trim();
                        if (t) return t;
                    }
                }

                // 4. aria-labelledby
                var llby = el.getAttribute('aria-labelledby');
                if (llby) {
                    var refs = llby.split(' ');
                    var parts = [];
                    for (var r = 0; r < refs.length; r++) {
                        var ref = document.getElementById(refs[r]);
                        if (ref) parts.push(ref.textContent.trim());
                    }
                    if (parts.length) return parts.join(' ');
                }

                // 5. Preceding sibling <label>
                var sib = el.previousElementSibling;
                var sibCount = 0;
                while (sib && sibCount < 4) {
                    if (sib.tagName && sib.tagName.toLowerCase() === 'label') {
                        var t2 = sib.textContent.trim();
                        if (t2) return t2;
                    }
                    sib = sib.previousElementSibling;
                    sibCount++;
                }

                // 6. <fieldset><legend>
                var fs = el;
                for (var j = 0; j < 6 && fs; j++, fs = fs.parentElement) {
                    if (fs.tagName && fs.tagName.toLowerCase() === 'fieldset') {
                        var leg = fs.querySelector('legend');
                        if (leg && leg.textContent.trim()) return leg.textContent.trim();
                        break;
                    }
                }

                // 7. Adjacent sibling with label-like class
                var sib2 = el.previousElementSibling;
                if (sib2) {
                    var cls2 = (sib2.className || '').toLowerCase();
                    if (/label|title|heading/.test(cls2)) {
                        var t3 = sib2.textContent.trim();
                        if (t3 && t3.length < 80) return t3;
                    }
                }

                // 8. Parent container short text (floating label / Material UI / Bootstrap)
                var par = el.parentElement;
                for (var k = 0; k < 3 && par; k++, par = par.parentElement) {
                    // Clone the container, remove the input itself, read remaining text
                    var clone = par.cloneNode(true);
                    var inputs = clone.querySelectorAll('input,textarea,select,button');
                    for (var m = 0; m < inputs.length; m++) inputs[m].remove();
                    var remaining = clone.textContent.trim();
                    if (remaining && remaining.length > 0 && remaining.length < 60) {
                        return remaining;
                    }
                }

                return '';
                """,
                element, element_id, element_name
            )
            return (result or '').strip()
        except Exception as e:
            logger.debug(f"Label JS lookup failed: {e}")
            return ''