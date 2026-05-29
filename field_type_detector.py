# data/field_type_detector.py
import re
from typing import Dict, List, Optional
from .field_extractor import FormField
import logging

logger = logging.getLogger(__name__)

class FieldTypeDetector:
    """Detects field types based on multiple identifiers"""
    
    def __init__(self):
        self.patterns = self._compile_patterns()
    
    # HTML input type → logical field type, highest priority.
    # A <input type="tel"> is ALWAYS a phone field, even if it has autocomplete="email".
    # A <input type="email"> is ALWAYS an email field.
    # These shortcuts prevent attribute-value pollution from causing wrong detections.
    _HTML_TYPE_PRIORITY = {
        'tel':      'phone',
        'email':    'email',
        'url':      'website',
    }

    # Standard HTML autocomplete attribute values → logical field type.
    # The autocomplete attribute is set by developers specifically to describe the
    # field's purpose — it is one of the most reliable signals available.
    # Reference: https://html.spec.whatwg.org/multipage/form-control-infrastructure.html
    _AUTOCOMPLETE_MAP = {
        'given-name':       'first_name',
        'additional-name':  'first_name',  # middle name → treat as first
        'family-name':      'last_name',
        'name':             'full_name',
        'honorific-prefix': 'first_name',
        'email':            'email',
        'tel':              'phone',
        'tel-national':     'phone',
        'tel-local':        'phone',
        'organization':     'company',
        'organization-title': 'job_title',
        'url':              'website',
        'street-address':   'address',
        'address-line1':    'address',
        'address-line2':    'address',
        'postal-code':      'zip',
        'country':          'country',
        'country-name':     'country',
        'address-level1':   'state',    # state / province / region
        'address-level2':   'city',     # city / locality
        'bday':             'text',     # birthday — skip
        'username':         'username',
        'new-password':     'password',
        'current-password': 'password',
    }

    def detect(self, field: FormField) -> str:
        """
        Detect the type of data a field expects.

        Priority order:
        1. Math CAPTCHA — check label text only (before HTML-type shortcut).
        2. HTML input type (type="tel" → phone, type="email" → email, type="url" → website).
        2.5 autocomplete attribute — standard HTML signal, highly reliable when set.
        3. Pattern matching against name, id, placeholder, and label.
        4. Fallback to raw HTML field_type.
        """
        # Priority 0: <textarea> is ALWAYS a message field.
        if field.tag_name == 'textarea':
            return 'message'

        # Priority 1: Math CAPTCHA — check label text first.
        if field.label:
            cleaned_label = self._clean_label(field.label)
            math_patterns = self.patterns.get('math_captcha', [])
            if any(p.search(cleaned_label) for p in math_patterns):
                logger.info(f"Math CAPTCHA field detected: label='{field.label[:60]}'")
                return 'math_captcha'

        # Priority 2: HTML type attribute (unambiguous)
        if field.field_type in self._HTML_TYPE_PRIORITY:
            resolved = self._HTML_TYPE_PRIORITY[field.field_type]
            logger.debug(f"Field '{field.name}' resolved by HTML type '{field.field_type}' → '{resolved}'")
            return resolved

        # Priority 2.5: autocomplete attribute (developer-specified purpose).
        # This catches many cases that pattern matching misses:
        #   <input type="text" autocomplete="given-name"> → first_name
        #   <input type="text" autocomplete="organization"> → company
        # Only apply when autocomplete is set to a known semantic value (not 'on'/'off').
        ac = getattr(field, 'autocomplete', '').lower().strip()
        if ac and ac not in ('on', 'off', ''):
            mapped = self._AUTOCOMPLETE_MAP.get(ac)
            if mapped and mapped != 'text':  # don't use 'text' — it's a fallback type
                logger.debug(f"Field '{field.name}' resolved by autocomplete='{ac}' → '{mapped}'")
                return mapped

        identifiers = self._collect_identifiers(field)

        # Priority 3: Pattern matching (name/id/placeholder/label only).
        # Skip 'math_captcha' here — it was already handled in Priority 1.
        for field_type, patterns in self.patterns.items():
            if field_type == 'math_captcha':
                continue
            if self._matches_patterns(identifiers, patterns):
                logger.debug(f"Field '{field.name}' detected as '{field_type}'")
                return field_type

        # Priority 4: Fallback to HTML input type
        logger.debug(f"Field '{field.name}' using default type: {field.field_type}")
        return field.field_type

    # Characters / strings appended to labels as required-field indicators.
    # e.g. "Name *", "Email (required)", "Phone*", "Message **"
    _LABEL_CLEANUP = re.compile(
        r'[\*\†\‡]+|'           # asterisks and dagger symbols
        r'\s*\(required\)\s*|'  # (required)
        r'\s*\(optional\)\s*|'  # (optional)
        r'\s*\[required\]\s*|'  # [required]
        r'\s*required\s*$',     # trailing word "required"
        re.IGNORECASE,
    )

    @classmethod
    def _clean_label(cls, text: str) -> str:
        """Strip required-field markers from label text so patterns match cleanly.
        e.g. 'Name *' → 'name', 'Email (required)' → 'email'
        """
        return cls._LABEL_CLEANUP.sub('', text).strip().lower()

    def _collect_identifiers(self, field: FormField) -> List[str]:
        """
        Collect reliable text identifiers for field-type pattern matching.

        IMPORTANT: We deliberately do NOT include generic attribute values here.
        Many form plugins add attributes like autocomplete="email", data-validate="email",
        or aria-describedby="email-helper" to phone/name fields — including those would
        cause the phone field to be misidentified as email type.

        We rely only on the four most trustworthy, human-readable signals:
        name attribute, id attribute, placeholder text, and associated label text.

        Label text is cleaned of required-field markers ('*', '(required)', etc.)
        before being added — "Name *" becomes "name" so r'^name$' matches correctly.
        Placeholder text is NOT cleaned (its content is intentional, e.g. 'Marketing').
        """
        identifiers = []
        if field.name:
            identifiers.append(field.name.lower())
        if field.id:
            identifiers.append(field.id.lower())
        if field.placeholder:
            identifiers.append(field.placeholder.lower())
        if field.label:
            cleaned = self._clean_label(field.label)
            if cleaned:
                identifiers.append(cleaned)
        return identifiers
    
    def _matches_patterns(self, identifiers: List[str], patterns: List[re.Pattern]) -> bool:
        """Check if any identifier matches any pattern"""
        for identifier in identifiers:
            for pattern in patterns:
                if pattern.search(identifier):
                    return True
        return False
    
    def _compile_patterns(self) -> Dict[str, List[re.Pattern]]:
        """Compile regex patterns for field detection."""
        patterns = {
            'first_name': [
                r'first.?name', r'fname', r'given.?name', r'firstname',
                r'first_name', r'givenname', r'given_name', r'forename',
                r'name.*first', r'your.*first',
                # Bare sub-labels: "First" / "Given" shown below the input
                # (Gravity Forms, WPForms, Contact Form 7 multi-column name fields)
                r'^first$', r'^given$', r'^forename$',
            ],
            'last_name': [
                r'last.?name', r'lname', r'surname', r'family.?name',
                r'lastname', r'last_name', r'familyname', r'family_name',
                r'name.*last', r'your.*last',
                # Bare sub-labels
                r'^last$', r'^surname$', r'^family$',
            ],
            'full_name': [
                r'full.?name', r'your.?name', r'contact.*name',
                r'complete.*name', r'customer.*name', r'fullname', r'full_name',
                r'display.?name', r'^name$', r'^your name$',
            ],
            # IMPORTANT: 'subject' must come BEFORE 'email' so that fields like
            # "email_subject", "subject_email" or a subject field whose placeholder
            # accidentally contains "email" are correctly detected as subject, not email.
            'subject': [
                r'subject', r'topic', r'regarding', r'about', r'reason',
                r'message.*subject', r'inquiry.*subject', r'purpose',
                r'nature.*enquiry', r'nature.*inquiry', r'how can we help',
                r'how.*help', r'area.*interest', r'type.*inquiry',
                r'type.*enquiry', r'enquiry.*type', r'contact.*reason',
            ],
            'email': [
                r'email', r'e.?mail',
                # r'mail' without word boundaries is intentionally removed:
                # "mail" as a bare substring matches "email", "gmail", "hotmail".
                # Use \bmail\b so only a standalone "mail" field name matches.
                r'\bmail\b',
                r'contact.*email', r'your.*email',
                r'email.*address', r'e.?mail.*address', r'electronic.?mail',
            ],
            'phone': [
                r'phone', r'mobile', r'tel', r'contact.*number', r'telephone',
                r'cell', r'phone.*number', r'mobile.*number', r'telephone.*number',
                r'fax', r'whatsapp',
            ],
            'company': [
                r'company', r'organization', r'organisation', r'business', r'firm',
                r'corporate', r'company.*name', r'business.*name', r'employer',
                r'your.*company', r'your.*business', r'brand',
            ],
            'job_title': [
                r'job.?title', r'position', r'role', r'designation',
                r'job.*position', r'work.*title', r'occupation', r'your.*role',
                r'your.*position',
            ],
            'website': [
                r'website', r'web.*site', r'web.*address', r'your.*website',
                r'company.*website', r'business.*website',
            ],
            'city': [
                r'^city$', r'^town$', r'suburb', r'locality',
                r'st_city', r'user_city', r'billing_city', r'shipping_city',
                r'city.*name', r'town.*name',
            ],
            'address': [
                r'street', r'addr', r'physical.*address',
                r'mailing.*address', r'your.*address', r'business.*address',
                r'addressLine', r'address_1', r'address_line',
            ],
            'country': [
                r'country', r'nation', r'nationality',
                r'country.*name', r'nation.*name', r'your.*country',
            ],
            'message': [
                r'message', r'comment', r'enquiry', r'description', r'query',
                r'details', r'your.*message', r'requirements', r'notes',
                r'additional.*info', r'more.*info', r'project.*details',
                r'project.*brief', r'brief', r'tell.*us', r'anything.*else',
                r'your.*inquiry', r'your.*enquiry', r'your.*query',
                r'questions?$', r'write.*here',
            ],
            'hear_about': [
                r'hear.*about', r'heard.*about', r'find.*us', r'found.*us',
                r'how.*did.*you', r'how.*know', r'referred', r'referral',
                r'source', r'discover', r'learn.*about', r'where.*did.*you',
                r'how.*you.*hear', r'how.*find',
            ],
            'budget': [
                r'budget', r'price.*range', r'spend', r'investment',
                r'how.*much', r'estimated.*budget', r'project.*budget',
                r'cost.*range', r'price.*point',
            ],
            'service': [
                r'service.*interest', r'interested.*in', r'service.*type',
                r'product.*interest', r'which.*service', r'which.*product',
                r'service.*looking', r'looking.*for', r'type.*service',
                r'area.*interest', r'services.*needed', r'help.*with',
            ],
            # ── New field types ───────────────────────────────────────────────
            'industry': [
                r'industry', r'sector', r'vertical', r'type.*business',
                r'business.*type', r'field.*work', r'work.*in', r'your.*industry',
                r'market.*segment', r'niche', r'line.*business',
            ],
            'department': [
                r'department', r'dept', r'\bdivision\b', r'\bteam\b',
                r'your.*team', r'your.*department', r'which.*department',
            ],
            'company_size': [
                r'company.*size', r'size.*company', r'number.*employee',
                r'employee.*count', r'headcount', r'staff.*size',
                r'how.*many.*employee', r'team.*size', r'how.*large',
                r'number.*staff', r'workforce',
            ],
            'timeline': [
                r'timeline', r'timeframe', r'time.*frame', r'when.*start',
                r'project.*start', r'launch.*date', r'urgency', r'how.*soon',
                r'expected.*completion', r'delivery.*date', r'start.*date',
            ],
            'salutation': [
                r'^title$', r'^salutation$', r'^prefix$', r'^honorific$',
                r'mr.*ms', r'ms.*mr', r'dr.*mr', r'^mr$', r'^ms$',
                r'name.*prefix', r'how.*address',
            ],
            'project_type': [
                r'project.*type', r'type.*project', r'project.*kind',
                r'scope.*work', r'type.*work', r'work.*type',
                r'engagement.*type', r'service.*category',
            ],
            'zip': [
                r'zip', r'zip.?code', r'postal.*code', r'postcode', r'postal',
                r'pincode', r'post.*code',
            ],
            'state': [
                # Use word boundaries so we don't match 'statement', 'estate', etc.
                r'\bstate\b', r'\bprovince\b', r'\bregion\b', r'\bcounty\b', r'\bterritory\b',
                r'billing_state', r'shipping_state', r'user_state',
            ],
            'username': [
                r'user.?name', r'\blogin\b', r'userid', r'account.*name',
            ],
            'password': [
                # Use word boundaries so we don't match 'bypass', 'surpass', 'compass'
                r'\bpassword\b', r'\bpass\b', r'\bpwd\b', r'\bsecret\b',
            ],
            # Text-based arithmetic CAPTCHA: "What is thirteen minus 6?"
            # Detected from label text (not name/id/placeholder which are generic).
            # Must come AFTER all real field types so it only fires when nothing
            # else matches — we never want to "solve" a legitimate numeric input.
            'math_captcha': [
                r'what\s+is\s+\w+[\s\w]*(plus|minus|times|divided|add|subtract|multiply)',
                r'(plus|minus|times|divided\s+by|added\s+to|subtracted\s+from|multiplied\s+by)'
                r'[\s\w]*\?',
                r'\b(sum|difference|product|result)\s+of\b',
                r'calculate\s+\w+[\s\w]*(plus|minus|times)',
                r'enter\s+the\s+(answer|result|sum|value)',
                r'solve\s*[:\-]?\s*\w+[\s\w]*(plus|minus|times)',
                r'how\s+much\s+is\s+\w+[\s\w]*(plus|minus|times)',
                r'type\s+the\s+(answer|sum|result)',
                r'anti.?spam.*question',
                r'spam.*(check|question|protection)',
                r'human\s+verification\s+question',
            ],
        }
        
        # Compile all patterns
        compiled = {}
        for field_type, pattern_list in patterns.items():
            compiled[field_type] = [
                re.compile(pattern, re.IGNORECASE) for pattern in pattern_list
            ]
        
        return compiled