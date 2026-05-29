# data/value_generator.py
import random
import string
from datetime import datetime
from typing import Any, Dict, Optional, Union
import logging
from .field_extractor import FormField
from .field_type_detector import FieldTypeDetector

logger = logging.getLogger(__name__)

# Try to import Faker for better fake data generation
try:
    from faker import Faker
    FAKE_AVAILABLE = True
except ImportError:
    FAKE_AVAILABLE = False
    logger.warning("Faker library not available. Using basic random data generation.")

class ValueGenerator:
    """Generates appropriate values for form fields using user data when available"""

    def __init__(
        self,
        user_data: Optional[Dict[str, Any]] = None,
        page_context: Optional[Dict[str, Any]] = None,
    ):
        self.field_detector = FieldTypeDetector()
        self.user_data = user_data or {}
        self.page_context = page_context or {}
        self.default_values = self._create_default_values()
        self.common_values = self._create_common_values()

        # Initialize Faker if available
        if FAKE_AVAILABLE:
            self.faker = Faker()
        else:
            self.faker = None
    
    def generate(self, field: FormField) -> Any:
        """Generate an appropriate value for a field using user data if available"""
        field_type = self.field_detector.detect(field)

        # For select dropdowns with known options, pick the best matching option
        # BEFORE checking user data — the returned value must be EXACT option text
        # so Select.select_by_visible_text() works perfectly.
        if field.tag_name == 'select' and field.options:
            best = self._pick_best_select_option(field_type, field)
            if best:
                logger.debug(f"Select field '{field.name}' ({field_type}) → '{best}'")
                return best

        # First, try to get value from user data
        user_value = self._get_user_value_for_field(field_type, field)
        if user_value is not None:
            logger.debug(f"Using user-provided value for '{field.name}' ({field_type}): {str(user_value)[:50]}...")
            return user_value

        # If no user data, try to use default values
        if field_type in self.default_values:
            value = self.default_values[field_type]
            if callable(value):
                return value(field)
            return value

        # Generate based on HTML input type
        return self._generate_by_input_type(field)
    
    # ── Smart select option picker ────────────────────────────────────────────

    # Keyword sets for each field type — used to score dropdown options.
    # Keys = field_type strings; values = ordered lists of (keyword, score) tuples.
    # Higher score = stronger signal.  The option with the highest total score wins.
    _SELECT_KEYWORDS: Dict[str, list] = {
        'hear_about': [
            ('google', 10), ('search engine', 10), ('search', 8),
            ('linkedin', 9), ('referral', 9), ('colleague', 8), ('friend', 7),
            ('social media', 8), ('facebook', 7), ('twitter', 6), ('instagram', 6),
            ('advertisement', 6), ('ad ', 5), ('online', 5), ('email', 5),
            ('website', 4), ('blog', 4), ('event', 3), ('conference', 3),
            ('other', 1),
        ],
        'budget': [
            ('5,000', 8), ('10,000', 8), ('5k', 8), ('10k', 8),
            ('flexible', 7), ('negotiable', 7), ('not sure', 6), ("don't know", 6),
            ('less than', 5), ('under', 5), ('1,000', 4), ('2,000', 4),
            ('25,000', 3),
        ],
        'service': [
            ('consulting', 9), ('general', 8), ('inquiry', 8), ('other', 7),
            ('partnership', 7), ('support', 6), ('information', 6),
        ],
        'industry': [
            ('technology', 10), ('software', 10), ('it ', 9), ('tech', 9),
            ('marketing', 8), ('digital', 7), ('media', 7),
            ('healthcare', 6), ('finance', 6), ('financial', 6),
            ('retail', 5), ('education', 5), ('manufacturing', 5),
            ('consulting', 5), ('real estate', 4), ('other', 1),
        ],
        'department': [
            ('marketing', 10), ('sales', 9), ('business development', 9),
            ('management', 8), ('operations', 7), ('finance', 6),
            ('hr', 5), ('human resources', 5), ('it', 5), ('technology', 5),
            ('other', 1),
        ],
        'company_size': [
            ('1-10', 6), ('11-50', 8), ('51-200', 9), ('1-50', 7),
            ('10-50', 7), ('50-200', 8), ('100', 7), ('200', 7),
            ('small', 6), ('medium', 8), ('startup', 5),
            ('1,000', 3), ('enterprise', 3), ('large', 3),
        ],
        'timeline': [
            ('immediately', 10), ('asap', 10), ('urgent', 9),
            ('1 month', 9), ('1-3 month', 9), ('2-4 week', 8),
            ('3 month', 8), ('3-6 month', 7), ('6 month', 5),
            ('flexible', 7), ('not sure', 6), ("don't know", 6),
            ('1 year', 3), ('long term', 3),
        ],
        'salutation': [
            ('mr', 10), ('ms', 9), ('mrs', 8), ('dr', 7),
            ('prof', 6), ('mx', 5), ('miss', 5),
        ],
        'project_type': [
            ('consulting', 10), ('advisory', 9), ('new project', 9),
            ('website', 8), ('web', 8), ('app', 7), ('application', 7),
            ('marketing', 7), ('branding', 6), ('design', 6),
            ('general', 5), ('other', 4),
        ],
        'country': [
            ('united states', 15), ('usa', 14), ('us', 10),
            ('canada', 8), ('united kingdom', 7), ('uk', 6),
            ('australia', 6), ('germany', 5), ('france', 5), ('india', 5),
        ],
        'state': [
            ('california', 6), ('ca', 6), ('new york', 5), ('ny', 5),
            ('texas', 4), ('tx', 4), ('florida', 4), ('fl', 4),
        ],
        'job_title': [
            ('manager', 9), ('director', 9), ('executive', 9), ('ceo', 8),
            ('president', 8), ('owner', 8), ('founder', 8), ('vp', 7),
            ('coordinator', 7), ('analyst', 6), ('consultant', 6),
            ('developer', 5), ('engineer', 5), ('other', 1),
        ],
    }

    # Options that should always be skipped (placeholders, not real values)
    _SKIP_OPTION_FRAGMENTS = (
        'select', 'choose', 'please', '---', '...', 'pick',
        'none', 'n/a', '--',
    )

    def _pick_best_select_option(self, field_type: str, field: 'FormField') -> Optional[str]:
        """
        Inspect the actual options of a <select> element and return the EXACT
        text of the best matching option for this field_type.

        Algorithm:
        1. Filter out placeholder/invalid options (empty, "Please select", etc.)
        2. For field types with keyword maps, score each option and pick highest.
        3. For name-like fields, return the first real option (not a placeholder).
        4. For unknown field types, return first real option.

        Returns None if no suitable option is found (caller falls through to
        user_data / default_values / generate_by_input_type).
        """
        real_options = [
            opt for opt in field.options
            if opt and opt.strip()
            and not any(frag in opt.lower() for frag in self._SKIP_OPTION_FRAGMENTS)
        ]
        if not real_options:
            return None

        # If user supplied a value for this field type, try to find a matching option
        # (exact or partial) so we respect the user's preference while guaranteeing
        # we return EXACT option text for select_by_visible_text().
        user_val = self._get_user_value_for_field(field_type, field)
        if user_val and isinstance(user_val, str):
            uv_lower = user_val.strip().lower()
            # Exact match first
            for opt in real_options:
                if opt.strip().lower() == uv_lower:
                    return opt
            # Partial: user value contained within option text or vice versa
            for opt in real_options:
                opt_lower = opt.lower()
                if uv_lower in opt_lower or opt_lower in uv_lower:
                    return opt

        # Score-based selection for known field types
        if field_type in self._SELECT_KEYWORDS:
            kw_list = self._SELECT_KEYWORDS[field_type]
            best_opt, best_score = None, -1
            for opt in real_options:
                opt_lower = opt.lower()
                score = sum(sc for kw, sc in kw_list if kw in opt_lower)
                if score > best_score:
                    best_score, best_opt = score, opt
            if best_opt and best_score > 0:
                return best_opt
            # No keyword matched — return first real option
            return real_options[0]

        # For country fields (fallback when not in keyword map)
        if field_type == 'country':
            for candidate in ('United States', 'US', 'USA', 'United States of America'):
                if candidate in field.options:
                    return candidate
            # Score any option for 'united states' substring
            for opt in real_options:
                if 'united states' in opt.lower() or opt.strip().upper() in ('US', 'USA'):
                    return opt
            return real_options[0]

        # For text-like fields where user data will be typed directly, don't
        # constrain to a dropdown option (return None, let caller handle it).
        text_types = {'first_name', 'last_name', 'full_name', 'email', 'phone',
                      'company', 'address', 'city', 'zip', 'website', 'message',
                      'subject', 'username', 'password'}
        if field_type in text_types:
            return None

        # Unknown/generic field type — return first real option (safer than full_name)
        return real_options[0]

    # ── Phone normalisation ───────────────────────────────────────────────────

    @staticmethod
    def _clean_phone(raw: str) -> str:
        """
        Normalise a raw phone string to a clean 10-digit US format.

        Handles:
        - Leading country codes  (+1, 1, 0)
        - International format   09342258440 → 934-225-8440
        - Already clean numbers  9342258440  → 934-225-8440
        - Formatted numbers      (555) 123-4567 → kept as-is

        Falls back to a random valid US number if the input can't be parsed.
        """
        import re
        if not raw:
            return '+1 (555) 123-4567'

        # Strip everything except digits
        digits = re.sub(r'\D', '', raw)

        # Remove leading country-code prefix
        if len(digits) == 11 and digits.startswith('1'):
            digits = digits[1:]
        elif len(digits) == 12 and digits.startswith('91'):
            # Indian numbers starting with 91 — strip country code
            digits = digits[2:]
        elif len(digits) > 10 and digits.startswith('0'):
            # Numbers starting with 0 (e.g. Indian 09342258440) — strip leading 0
            digits = digits.lstrip('0')
            # If still > 10 digits it's likely an international format with country code
            if len(digits) > 10:
                digits = digits[-10:]

        # Must end up with 10 valid US digits
        if len(digits) != 10 or digits[0] in ('0', '1'):
            # Generate a valid US number if we can't parse the input
            import random
            area     = random.randint(200, 989)
            exchange = random.randint(200, 989)
            number   = random.randint(1000, 9999)
            digits   = f'{area}{exchange}{number}'

        area, exchange, number = digits[:3], digits[3:6], digits[6:]
        return f'({area}) {exchange}-{number}'

    def _get_user_value_for_field(self, field_type: str, field: FormField) -> Any:
        """Get user value for a specific field type"""
        # Map of field_type to possible user data keys
        field_to_user_key = {
            'first_name': ['firstName', 'first_name', 'first', 'fname'],
            'last_name': ['lastName', 'last_name', 'last', 'lname', 'surname'],
            'full_name': ['fullName', 'full_name', 'Full-Name', 'name', 'contact_name'],
            'email': ['email', 'e-mail', 'mail'],
            'phone': ['phone', 'telephone', 'Telephone-Number', 'mobile', 'cell'],
            'company': ['companyName', 'company', 'company-name', 'business', 'organization'],
            'job_title': ['jobTitle', 'job_title', 'job-title', 'position', 'title'],
            'website': ['website', 'url', 'site'],
            'address': ['address', 'street', 'location'],
            'city': ['city', 'town'],
            'country': ['country', 'nation'],
            'subject': ['subject', 'topic', 'title'],
            'message': ['message', 'Message', 'help', 'comment', 'description'],
            'hear_about': ['hearAbout', 'hear_about', 'how_found', 'source'],
            'budget': ['budget'],
            'service': ['service', 'serviceType', 'service_type'],
            'zip': ['zip', 'postalCode', 'postcode'],
            'state': ['state', 'province', 'region'],
            'username': ['username', 'userName', 'login'],
            'password': ['password', 'pass', 'app_password', 'app_password_clean']
        }

        # ── Message: always use the user's custom message when provided ────────
        # The user typed this in the frontend — respect it regardless of length.
        # Only fall through to generated messages when no user message exists.
        if field_type == 'message':
            for key in ['message', 'Message', 'help', 'comment', 'description']:
                raw_msg = self.user_data.get(key, '')
                if raw_msg and str(raw_msg).strip():
                    return str(raw_msg).strip()
            # No user message — fall through to generated messages
            return self._generate_message(field)
        
        # Check for direct field_type match first
        if field_type in self.user_data and self.user_data[field_type]:
            raw = self.user_data[field_type]
            # Always clean phone numbers regardless of which code path gets the value
            if field_type == 'phone':
                return self._clean_phone(str(raw))
            return raw
        
        # Check for mapped user keys
        if field_type in field_to_user_key:
            for key in field_to_user_key[field_type]:
                if key in self.user_data and self.user_data[key]:
                    raw_val = self.user_data[key]
                    # Clean phone numbers to valid US format
                    if field_type == 'phone':
                        return self._clean_phone(str(raw_val))
                    return raw_val
        
        # Special case: full_name from first_name + last_name
        if field_type == 'full_name' and 'firstName' in self.user_data and 'lastName' in self.user_data:
            first = str(self.user_data['firstName']).strip()
            last = str(self.user_data['lastName']).strip()
            if first and last:
                return f"{first} {last}"

        # Split fullName into parts when a form has separate first/last fields.
        # e.g. user_data = {'fullName': 'Arun Raj L'} with no firstName/lastName keys.
        full_name_raw = (
            self.user_data.get('fullName') or
            self.user_data.get('full_name') or
            self.user_data.get('name') or ''
        ).strip()
        if full_name_raw:
            parts = full_name_raw.split()
            if field_type == 'first_name' and parts:
                return parts[0]   # first word → first name
            if field_type == 'last_name' and len(parts) > 1:
                return ' '.join(parts[1:])   # remaining words → last name
            if field_type == 'last_name' and parts:
                return parts[-1]  # single-word name: use it as last name too

        return None
    
    def _create_default_values(self) -> Dict[str, Any]:
        """Create default values for common field types"""
        default_values = {
            'first_name': self._generate_first_name,
            'last_name': self._generate_last_name,
            'full_name': self._generate_full_name,
            'email': self._generate_email,
            'phone': self._generate_phone,
            'company': self._generate_company,
            'job_title': self._generate_job_title,
            'website': self._generate_website,
            'address': self._generate_address,
            'city': self._generate_city,
            'country': self._generate_country,
            # Subject is generated from page-context templates so it always matches
            # the business type inferred from the page (marketing_agency → "Digital
            # Marketing Services Inquiry", etc.).  _generate_subject() falls back to
            # the 'general' pool when no context is available.
            'subject': self._generate_subject,
            'message': self._generate_message,
            'zip': self._generate_zip,
            'state': self._generate_state,
            'username': self._generate_username,
            'password': self._generate_password,
            'hear_about': lambda f: random.choice([
                'Google Search', 'LinkedIn', 'Referral', 'Online Search', 'Social Media'
            ]),
            'budget': lambda f: random.choice([
                'Less than $5,000', '$5,000 - $10,000', '$10,000 - $25,000', 'Flexible'
            ]),
            'service': lambda f: random.choice([
                'General Inquiry', 'Partnership', 'Consulting', 'Other'
            ]),
            # ── New field types ────────────────────────────────────────────────
            'industry': lambda f: random.choice([
                'Technology', 'Marketing', 'Healthcare', 'Finance', 'Retail',
                'Education', 'Consulting', 'Manufacturing',
            ]),
            'department': lambda f: random.choice([
                'Marketing', 'Sales', 'Management', 'Operations', 'Business Development',
            ]),
            'company_size': lambda f: random.choice([
                '11-50', '51-200', '1-50', 'Small (1-50)',
            ]),
            'timeline': lambda f: random.choice([
                '1-3 Months', 'ASAP', 'Immediately', 'Within 3 Months', 'Flexible',
            ]),
            'salutation': lambda f: random.choice(['Mr.', 'Ms.', 'Mr', 'Ms']),
            'project_type': lambda f: random.choice([
                'Consulting', 'New Project', 'General Inquiry', 'Other',
            ]),
            # Text-based arithmetic CAPTCHA: solve the math problem in the label
            'math_captcha': self._solve_math_captcha,
        }
        return default_values
    
    def _create_common_values(self) -> Dict[str, list]:
        """Create common values for various fields"""
        return {
            'cities': ['New York', 'London', 'Tokyo', 'Sydney', 'Berlin'],
            'countries': ['United States', 'Canada', 'UK', 'Australia', 'Germany'],
            'states': ['CA', 'NY', 'TX', 'FL', 'IL'],
            'domains': ['gmail.com', 'yahoo.com', 'outlook.com', 'icloud.com'],
            'companies': ['Tech Solutions Inc.', 'Global Innovations', 'Digital Ventures', 
                         'Creative Solutions', 'Business Partners LLC'],
            'job_titles': ['Business Development Manager', 'Sales Director', 'Marketing Manager',
                          'Project Coordinator', 'Account Executive'],
        }
    
    # Generation methods using Faker when available, fallback to basic generation
    def _generate_first_name(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.first_name()
        return random.choice(['John', 'Jane', 'Robert', 'Emily', 'Michael', 'Sarah', 'David', 'Lisa'])
    
    def _generate_last_name(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.last_name()
        return random.choice(['Smith', 'Johnson', 'Williams', 'Brown', 'Jones', 'Miller', 'Davis', 'Wilson'])
    
    def _generate_full_name(self, field: Optional[FormField] = None) -> str:
        return f"{self._generate_first_name()} {self._generate_last_name()}"
    
    def _generate_email(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.email()
        
        first = self._generate_first_name().lower()
        last = self._generate_last_name().lower()
        domain = random.choice(self.common_values['domains'])
        random_num = random.randint(100, 999)
        return f"{first}.{last}{random_num}@{domain}"
    
    def _generate_phone(self, field: Optional[FormField] = None) -> str:
        """Generate a valid 10-digit US phone number in (NXX) NXX-XXXX format."""
        # Avoid area codes starting with 0 or 1 (invalid in NANP)
        area     = random.randint(200, 989)
        exchange = random.randint(200, 989)
        number   = random.randint(1000, 9999)
        return f"({area}) {exchange}-{number}"
    
    def _generate_password(self, field: Optional[FormField] = None) -> str:
        """Generate password"""
        length = 12
        chars = string.ascii_letters + string.digits + '!@#$%^&*'
        return ''.join(random.choice(chars) for _ in range(length))

    # ── Math CAPTCHA solver ───────────────────────────────────────────────────

    # Number-word → integer mapping (covers 0–99)
    _NUM_WORDS = {
        'zero': 0, 'one': 1, 'two': 2, 'three': 3, 'four': 4,
        'five': 5, 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9,
        'ten': 10, 'eleven': 11, 'twelve': 12, 'thirteen': 13,
        'fourteen': 14, 'fifteen': 15, 'sixteen': 16, 'seventeen': 17,
        'eighteen': 18, 'nineteen': 19, 'twenty': 20, 'thirty': 30,
        'forty': 40, 'fifty': 50, 'sixty': 60, 'seventy': 70,
        'eighty': 80, 'ninety': 90, 'hundred': 100,
    }

    @classmethod
    def _word_to_int(cls, token: str) -> Optional[int]:
        """Convert a single number word or digit string to an integer."""
        token = token.strip().lower()
        if token.isdigit():
            return int(token)
        return cls._NUM_WORDS.get(token)

    @classmethod
    def _parse_number(cls, tokens: list, pos: int):
        """
        Parse a (possibly compound) number starting at tokens[pos].
        Handles: "thirteen" → 13, "twenty five" → 25, "6" → 6.
        Returns (value, next_pos) or (None, pos) on failure.
        """
        val = cls._word_to_int(tokens[pos]) if pos < len(tokens) else None
        if val is None:
            return None, pos
        pos += 1
        # Compound: "twenty" + "one"  →  20 + 1 = 21
        if pos < len(tokens):
            addon = cls._word_to_int(tokens[pos])
            if addon is not None and addon < 10 and val in (20, 30, 40, 50, 60, 70, 80, 90):
                val += addon
                pos += 1
        return val, pos

    @classmethod
    def _solve_math_captcha(cls, field: Optional[FormField] = None) -> str:
        """
        Parse a math question from the field's label text and return the answer.

        Handles questions like:
          "What is thirteen minus 6?"       → "7"
          "What is 5 plus seven?"           → "12"
          "What is 4 times 3?"              → "12"
          "What is twenty divided by 4?"    → "5"
          "What is twenty five minus 10?"   → "15"
          "3 + 9 = ?"                       → "12"

        Returns the integer answer as a string.
        Falls back to "7" if the expression cannot be parsed (better than a
        random word that fails validation every time).
        """
        import re as _re

        label = (getattr(field, 'label', '') or '').lower()
        if not label:
            return '7'

        # ── Step 1: Normalise operator words → symbols ────────────────────────
        label = _re.sub(r'\bplus\b|\badded?\s+to\b',                '+', label)
        label = _re.sub(r'\bminus\b|\bsubtracted?\s+from\b|\bless\b', '-', label)
        label = _re.sub(r'\btimes\b|\bmultiplied?\s+by\b',            '*', label)
        label = _re.sub(r'\bdivided?\s+by\b',                         '/', label)

        # ── Step 2: Collapse compound number words FIRST ──────────────────────
        # "twenty five" → 25, "thirty two" → 32, etc.
        # Must be done before individual replacements so "twenty" and "five" aren't
        # replaced separately giving "20 5" instead of "25".
        _TENS = {'twenty': 20, 'thirty': 30, 'forty': 40, 'fifty': 50,
                 'sixty': 60, 'seventy': 70, 'eighty': 80, 'ninety': 90}
        _ONES = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
                 'six': 6, 'seven': 7, 'eight': 8, 'nine': 9}
        tens_re  = '|'.join(_TENS.keys())
        ones_re  = '|'.join(_ONES.keys())
        compound = _re.compile(
            r'\b(' + tens_re + r')\s*[-\s]?\s*(' + ones_re + r')\b'
        )
        def _replace_compound(m):
            return str(_TENS[m.group(1)] + _ONES[m.group(2)])
        label = compound.sub(_replace_compound, label)

        # ── Step 3: Replace remaining individual number words with digits ──────
        # Sort longest first to avoid "thirteen" → "1 3" (never happens with our
        # list, but good practice)
        for word, val in sorted(cls._NUM_WORDS.items(), key=lambda x: -len(x[0])):
            label = _re.sub(r'\b' + word + r'\b', str(val), label)

        # ── Step 4: Extract  number  operator  number ─────────────────────────
        m = _re.search(r'(\d+)\s*([+\-*/])\s*(\d+)', label)
        if not m:
            logger.debug(f"Math CAPTCHA: could not parse expression from '{label}'")
            return '7'

        try:
            a   = int(m.group(1))
            op  = m.group(2)
            b   = int(m.group(3))
            if   op == '+': result = a + b
            elif op == '-': result = a - b
            elif op == '*': result = a * b
            elif op == '/': result = a // b if b != 0 else 0
            else:           result = 0
            logger.info(f"Math CAPTCHA solved: {a} {op} {b} = {result}")
            return str(result)
        except Exception as e:
            logger.warning(f"Math CAPTCHA solve error: {e}")
            return '7'
    
    # ── Context-aware message templates ──────────────────────────────────────
    # Keyed by business_type from PageContextExtractor.
    # Each entry is a list of (subject, message) pairs so both are coherent.
    _CONTEXT_MESSAGES = {
        'marketing_agency': [
            ("Digital Marketing Services Inquiry",
             "Hi, I came across your agency while researching digital marketing partners for our business. "
             "We're looking to improve our online presence and drive more qualified leads through SEO, "
             "paid advertising, and content strategy. I'd love to learn more about your packages and "
             "approach. Could someone from your team reach out to discuss how you might help us grow? "
             "Looking forward to connecting."),
            ("Interested in Your Marketing Services",
             "Hello! We're a growing company looking to scale our marketing efforts and your agency "
             "stood out during our research. We're particularly interested in your social media and "
             "PPC capabilities. Could you share some information on your process, typical timelines, "
             "and pricing? I'm ready to move forward once I find the right partner."),
        ],
        'web_design': [
            ("Website Design Project Inquiry",
             "Hi there, I'm looking to redesign our company website and came across your portfolio — "
             "the work you've done really impressed me. We need a modern, fast, and mobile-friendly "
             "site that converts visitors into leads. I'd love to discuss the project scope, timeline, "
             "and your development process. Please get in touch at your convenience!"),
            ("Web Development Services — New Project",
             "Hello! We have an upcoming web development project and are evaluating agencies. "
             "I've reviewed your work and think you'd be a great fit. Could you share your "
             "availability and general pricing for a business website? I'm ready to get started "
             "and would appreciate a quick call to discuss requirements."),
        ],
        'software': [
            ("Software Solution Inquiry",
             "Hi, I'm exploring software solutions for our organization and your platform looks like "
             "it could be exactly what we need. I'd love to learn more about your features, "
             "integration options, and pricing tiers. Could someone from your sales team reach out "
             "to schedule a product demo? Looking forward to hearing from you."),
            ("Request for Product Demo",
             "Hello! We're evaluating IT solutions for our team and your product caught our attention. "
             "Could you arrange a demo and share information about your enterprise pricing? "
             "We have around 50 users and are particularly interested in your reporting and "
             "automation features. Please feel free to contact me directly."),
        ],
        'legal': [
            ("Legal Services Inquiry",
             "Hello, I'm reaching out to inquire about your legal services. I have a matter I'd like "
             "to discuss with one of your attorneys at your earliest convenience. "
             "Please let me know how to proceed with scheduling a consultation. "
             "I look forward to hearing from you soon."),
            ("Consultation Request",
             "Good day. I am seeking legal counsel regarding a business matter and was referred to "
             "your firm. Could you please provide information on scheduling an initial consultation "
             "and your general fee structure? I appreciate your time and look forward to your response."),
        ],
        'medical': [
            ("Appointment Inquiry",
             "Hello, I'd like to inquire about scheduling an appointment at your practice. "
             "I'm a new patient looking for a qualified provider in this area. "
             "Could you please provide information on availability and your new patient process? "
             "I look forward to your response."),
            ("Patient Services Inquiry",
             "Hi, I came across your clinic while searching for healthcare providers in the area. "
             "I'd like to learn more about the services you offer and how to become a new patient. "
             "Please let me know the best way to schedule an initial consultation. Thank you!"),
        ],
        'real_estate': [
            ("Property Inquiry",
             "Hello, I'm interested in exploring real estate opportunities through your agency. "
             "I'm looking to either buy or invest in property and would love to discuss current "
             "listings and market conditions with one of your agents. "
             "Please reach out at your earliest convenience."),
            ("Real Estate Services — Buyer Inquiry",
             "Hi there, I'm in the market for a property and your agency was highly recommended. "
             "I'd love to learn more about your available listings and your buying process. "
             "Could someone from your team contact me to discuss my requirements in more detail?"),
        ],
        'consulting': [
            ("Business Consulting Inquiry",
             "Hello, I'm reaching out to explore consulting opportunities with your firm. "
             "We're a growing business facing some strategic challenges and believe we could "
             "benefit significantly from expert guidance. I'd love to schedule a brief introductory "
             "call to discuss how your team might be able to help us. Thank you for your time!"),
            ("Advisory Services — New Engagement",
             "Hi, our organization is looking for a consulting partner to help us improve "
             "operational efficiency and accelerate growth. Your firm's expertise caught my attention "
             "and I'd like to learn more about your engagement model and typical project scope. "
             "Could someone from your team reach out to start the conversation?"),
        ],
        'ecommerce': [
            ("Product / Wholesale Inquiry",
             "Hello, I came across your store and I'm very interested in your products. "
             "I'd like to inquire about bulk pricing, minimum order quantities, and your "
             "shipping terms for business accounts. Could someone from your sales team "
             "reach out to discuss a potential long-term partnership? Thank you!"),
            ("Business Account Inquiry",
             "Hi there, I'm looking to source products for our business and your store looks "
             "like a great fit. Could you share information about wholesale pricing and "
             "account setup for business buyers? I look forward to hearing from you."),
        ],
        'education': [
            ("Course / Program Inquiry",
             "Hello, I'm interested in enrolling in one of your programs and would like to "
             "learn more about the curriculum, schedule, and enrollment process. "
             "Could someone from your admissions team reach out to guide me through the next steps? "
             "I look forward to your response."),
            ("Training Services Inquiry",
             "Hi! I've been exploring professional development options and your courses look "
             "very relevant to what I need. Could you share more details about program content, "
             "duration, and pricing? I'm looking to start as soon as possible."),
        ],
        'finance': [
            ("Financial Services Inquiry",
             "Hello, I'm looking for a trusted financial partner to help with accounting, "
             "tax planning, and overall financial strategy for my business. "
             "I came across your firm and would love to schedule a consultation. "
             "Could you share your availability and initial consultation process? Thank you."),
            ("Accounting Services — New Client Inquiry",
             "Hi, I'm a business owner looking for reliable accounting and bookkeeping services. "
             "Your firm looks like a great fit. Could someone reach out to discuss your service "
             "packages and what the onboarding process looks like for a new client?"),
        ],
        'construction': [
            ("Project Estimate Request",
             "Hello, I'm planning a construction/renovation project and am looking for a "
             "reliable contractor to partner with. I'd love to get an estimate and discuss "
             "timelines and your project management approach. "
             "Could someone from your team reach out to discuss the details?"),
            ("Construction Services Inquiry",
             "Hi there, I came across your company while looking for contractors in the area "
             "and your work looks impressive. I have an upcoming project and would love to "
             "get a quote. Please contact me at your convenience to discuss the scope of work."),
        ],
        'events': [
            ("Event Services Inquiry",
             "Hello! I'm in the early stages of planning an upcoming event and your services "
             "look like exactly what I need. Could someone from your team reach out to discuss "
             "availability, packages, and pricing? I'd love to learn more about what you offer "
             "and how we can work together to make this event a success."),
            ("Event Planning — Inquiry",
             "Hi, I'm planning a corporate event and was referred to your company. I'd love to "
             "discuss venue options, catering, and event coordination. "
             "Could you please get in touch to schedule a brief consultation?"),
        ],
        'recruitment': [
            ("Recruitment Services — Hiring Inquiry",
             "Hello, our company is looking to hire for several key positions and we're "
             "evaluating recruitment agencies to partner with. I'd love to learn more about "
             "your specializations, process, and typical time-to-hire. "
             "Could someone from your team reach out to discuss a potential engagement?"),
            ("Talent Acquisition Partnership Inquiry",
             "Hi, we're scaling our team rapidly and need a reliable recruiting partner. "
             "Your agency's track record caught our attention. Could you share more about "
             "your approach and fee structure? We'd love to start the conversation."),
        ],
        'logistics': [
            ("Logistics / Shipping Services Inquiry",
             "Hello, I'm exploring logistics partners for our business and your services "
             "look like a strong fit for our shipping and warehousing needs. "
             "Could you provide information on your rates, coverage area, and service levels? "
             "I look forward to discussing a potential long-term partnership."),
            ("Freight Services — New Account Inquiry",
             "Hi there, our business is growing and we need a reliable logistics partner "
             "to handle increased shipping volume. I'd love to get a quote and discuss "
             "your freight solutions. Please reach out at your convenience."),
        ],
        'general': [
            ("Business Inquiry",
             "Hi there, I came across your website and I'm genuinely interested in what you offer. "
             "I'd love to learn more about your services and see if there's a good fit for what "
             "I'm currently working on. Could someone from your team please get in touch at your "
             "earliest convenience? I look forward to connecting. Thank you!"),
            ("Services Inquiry",
             "Hello! I'm in the process of evaluating partners for an upcoming project and your "
             "company stood out during my research. I'd appreciate the chance to discuss your "
             "capabilities and approach. Please feel free to reach out so we can set up a "
             "brief conversation. Looking forward to hearing from you."),
            ("General Inquiry",
             "Good day. I'm reaching out because I believe your services could be a strong "
             "match for what my business needs. I'd be grateful if someone from your team "
             "could contact me with more details about your offerings and how we might work "
             "together. Thank you for your time!"),
            ("Interested in Your Services",
             "Hi, I've been researching options in this space and your company caught my "
             "attention. I'd like to get a better understanding of your service packages "
             "and pricing. Looking forward to connecting — please don't hesitate to reach out."),
            ("Partnership / Collaboration Inquiry",
             "Hello! We're a growing business looking to expand our capabilities, and your "
             "company looks like it could provide exactly what we need. I'd love to schedule "
             "a quick call to discuss the details. Please let me know your availability. "
             "Thank you for your time!"),
        ],
    }

    def _generate_message(self, field: Optional[FormField] = None) -> str:
        """
        Generate a context-aware, relevant message based on the page's business type.
        Falls back to generic messages when no page context is available.

        If the user supplied their own message (≥80 chars), that is used instead
        (handled by _get_user_value_for_field before this method is ever called).
        """
        # Check if the user supplied their own message via user_data
        for key in ('message', 'Message', 'help', 'comment', 'description'):
            raw_msg = self.user_data.get(key, '')
            if raw_msg and str(raw_msg).strip():
                return str(raw_msg).strip()

        btype = self.page_context.get('business_type', 'general')
        templates = self._CONTEXT_MESSAGES.get(btype, self._CONTEXT_MESSAGES['general'])
        _, message = random.choice(templates)
        return message

    def _generate_subject(self, field: Optional[FormField] = None) -> str:
        """Generate a subject line relevant to the page's business type."""
        btype = self.page_context.get('business_type', 'general')
        templates = self._CONTEXT_MESSAGES.get(btype, self._CONTEXT_MESSAGES['general'])
        subject, _ = random.choice(templates)
        return subject
    
    def _generate_company(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.company()
        return random.choice(self.common_values['companies'])
    
    def _generate_job_title(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.job()
        return random.choice(self.common_values['job_titles'])
    
    def _generate_website(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.url()
        company = self._generate_company().lower().replace(' ', '').replace('.', '').replace(',', '')
        return f"https://www.{company}.com"
    
    def _generate_address(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.address().replace('\n', ', ')
        return f"{random.randint(100, 999)} {random.choice(['Main', 'Broadway', 'Park', 'Market'])} Street"
    
    def _generate_city(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.city()
        return random.choice(self.common_values['cities'])
    
    def _generate_country(self, field: Optional[FormField] = None) -> str:
        # Always default to United States — the vast majority of contact forms on
        # US-based websites have "United States" as an option.  A random Faker country
        # like "Ethiopia" or "Vanuatu" would fail to match any dropdown option, leaving
        # "Please select" selected.  Users who want a different country can supply it
        # in their user_data via the web UI.
        return 'United States'
    
    def _generate_zip(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.postcode()
        return f"{random.randint(10000, 99999)}"
    
    def _generate_state(self, field: Optional[FormField] = None) -> str:
        if self.faker:
            return self.faker.state_abbr()
        return random.choice(self.common_values['states'])
    
    def _generate_username(self, field: Optional[FormField] = None) -> str:
        first = self._generate_first_name().lower()
        last = self._generate_last_name().lower()
        return f"{first}.{last}{random.randint(1, 99)}"
    
    def _generate_by_input_type(self, field: FormField) -> Any:
        """Generate value based on HTML input type"""
        input_type = field.field_type
        
        # First check if user provided value for this field by name/id
        if field.name and field.name in self.user_data:
            return self.user_data[field.name]
        if field.id and field.id in self.user_data:
            return self.user_data[field.id]
        
        generators = {
            'email': self._generate_email,
            'tel': self._generate_phone,
            'url': self._generate_website,
            'number': lambda f: str(random.randint(1, 100)),
            'date': lambda f: datetime.now().strftime('%Y-%m-%d'),
            'time': lambda f: datetime.now().strftime('%H:%M'),
            'datetime-local': lambda f: datetime.now().strftime('%Y-%m-%dT%H:%M'),
            'month': lambda f: datetime.now().strftime('%Y-%m'),
            'week': lambda f: datetime.now().strftime('%Y-W%W'),
            'color': lambda f: f'#{random.randint(0, 255):02x}{random.randint(0, 255):02x}{random.randint(0, 255):02x}',
            'range': lambda f: str(random.randint(0, 100)),
            'checkbox': lambda f: True,
            'radio': lambda f: True,
            'textarea': self._generate_message,
        }
        
        if input_type in generators:
            return generators[input_type](field)
        
        # Default for text input - try to detect type first
        detected_type = self.field_detector.detect(field)
        if detected_type != 'text' and detected_type in self.default_values:
            value = self.default_values[detected_type]
            if callable(value):
                return value(field)
            return value

        # Heuristic fallback based on field name/placeholder/label hints.
        # Build a single hint string from all available field identifiers.
        hint = ' '.join(filter(None, [
            field.name, field.id, field.placeholder, field.label
        ])).lower()

        # ── Numeric fields ────────────────────────────────────────────────────
        if any(w in hint for w in ('how many', 'number of', 'count', 'quantity',
                                   'employees', 'headcount', 'staff')):
            return str(random.choice([10, 25, 50, 100, 250]))
        if any(w in hint for w in ('year', 'founded', 'birth', 'established')):
            return str(random.randint(2000, 2020))

        # ── Industry / sector ─────────────────────────────────────────────────
        if any(w in hint for w in ('industry', 'sector', 'vertical', 'niche', 'line of business')):
            return random.choice(['Technology', 'Marketing', 'Healthcare', 'Finance', 'Retail'])

        # ── Department / team ─────────────────────────────────────────────────
        if any(w in hint for w in ('department', 'dept', 'division', 'team')):
            return random.choice(['Marketing', 'Sales', 'Management', 'Operations'])

        # ── Company size ──────────────────────────────────────────────────────
        if any(w in hint for w in ('company size', 'size of company', 'team size',
                                   'employee count', 'workforce')):
            return '11-50'

        # ── Timeline / urgency ────────────────────────────────────────────────
        if any(w in hint for w in ('timeline', 'timeframe', 'time frame', 'when',
                                   'urgency', 'how soon', 'start date', 'launch')):
            return '1-3 Months'

        # ── Salutation / prefix ───────────────────────────────────────────────
        if any(w in hint for w in ('salutation', 'prefix', 'title', 'honorific')):
            return 'Mr.'

        # ── Project type ──────────────────────────────────────────────────────
        if any(w in hint for w in ('project type', 'type of project', 'scope', 'engagement')):
            return 'Consulting'

        # ── Hear about / referral source ──────────────────────────────────────
        if any(w in hint for w in ('hear', 'heard', 'find us', 'found', 'source',
                                   'discover', 'referral', 'how did')):
            return 'Google Search'

        # ── Budget / investment ───────────────────────────────────────────────
        if any(w in hint for w in ('budget', 'investment', 'spend', 'price range',
                                   'how much', 'cost')):
            return '$5,000 - $10,000'

        # ── Promo / coupon codes — leave blank (we never know the code) ───────
        if any(w in hint for w in ('promo', 'coupon', 'code', 'voucher', 'referral code',
                                   'discount')):
            return ''

        # ── Website / URL ─────────────────────────────────────────────────────
        if any(w in hint for w in ('website', 'url', 'web address', 'site')):
            return self._generate_website(field)

        # ── Address fields ────────────────────────────────────────────────────
        if any(w in hint for w in ('address', 'street', 'city', 'zip', 'postal',
                                   'state', 'country', 'province')):
            if 'city' in hint:
                return self._generate_city(field)
            if any(w in hint for w in ('zip', 'postal', 'postcode')):
                return self._generate_zip(field)
            if any(w in hint for w in ('state', 'province', 'region')):
                return self._generate_state(field)
            if 'country' in hint:
                return self._generate_country(field)
            return self._generate_address(field)

        # ── Final fallback ────────────────────────────────────────────────────
        # Unrecognised text fields in contact forms are most often extra name/text
        # fields with unusual attributes (no label, custom data-* attrs, etc.).
        # Use the user's full name rather than a generic phrase that looks wrong
        # in a "Name" box.  Never return a field type identifier like "industry"
        # or "department" as a typed value — that was the original bug.
        full_name = (
            self.user_data.get('fullName') or
            f"{self.user_data.get('firstName', '')} {self.user_data.get('lastName', '')}".strip()
        )
        return full_name if full_name else 'Business Inquiry'