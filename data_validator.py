"""
data_validator.py — Validate business info before starting automation.

Catches bad data early so you don't waste a 20k-URL run with an
invalid email address, missing message template, or malformed phone.
"""

import re
import logging
from typing import Dict, Any, List, Tuple

logger = logging.getLogger(__name__)

# Regex for basic email validation (not RFC-exhaustive, but catches obvious failures)
_EMAIL_RE = re.compile(
    r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$'
)

# Phone: at least 7 digits, optional +, spaces, dashes, parens
_PHONE_RE = re.compile(r'^[\+\(\)\s\-\d]{7,20}$')

# URL basic check
_URL_RE = re.compile(r'^https?://', re.IGNORECASE)


class DataValidationError(Exception):
    """Raised when business info fails validation."""
    def __init__(self, errors: List[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


class DataValidator:
    """
    Validates the user_data dict before automation starts.

    Call validate(user_data) — raises DataValidationError if critical
    fields are missing or malformed. Returns a list of warnings for
    non-critical issues (log them but don't block the run).
    """

    # Fields that MUST be present and non-empty
    REQUIRED = {
        'email':    'Contact email address',
        'fullName': 'Full name (or firstName + lastName)',
        'message':  'Message / inquiry text',
    }

    # Minimum message length — a 5-word message is suspicious
    MIN_MESSAGE_LEN = 50

    def validate(self, data: Dict[str, Any]) -> List[str]:
        """
        Validate data dict.
        Raises DataValidationError on critical failures.
        Returns list of warning strings for non-critical issues.
        """
        errors: List[str] = []
        warnings: List[str] = []

        # ── Required fields ──────────────────────────────────────────────
        for field, label in self.REQUIRED.items():
            val = str(data.get(field) or '').strip()
            if not val:
                # fullName can be assembled from firstName + lastName
                if field == 'fullName':
                    first = str(data.get('firstName') or '').strip()
                    last = str(data.get('lastName') or '').strip()
                    if not (first or last):
                        errors.append(f"Missing required field: {label}")
                else:
                    errors.append(f"Missing required field: {label}")

        # ── Email format ─────────────────────────────────────────────────
        email = str(data.get('email') or '').strip()
        if email and not _EMAIL_RE.match(email):
            errors.append(
                f"Invalid email format: '{email}'. "
                "Use the format user@domain.com"
            )

        # ── Phone format ─────────────────────────────────────────────────
        phone = str(data.get('phone') or data.get('Telephone-Number') or '').strip()
        if phone and not _PHONE_RE.match(phone):
            warnings.append(
                f"Phone number '{phone}' looks unusual — "
                "expected format: +1 (555) 123-4567"
            )
        if not phone:
            warnings.append(
                "No phone number provided — phone fields will be filled with a placeholder"
            )

        # ── Message quality ───────────────────────────────────────────────
        message = str(data.get('message') or '').strip()
        if message and len(message) < self.MIN_MESSAGE_LEN:
            warnings.append(
                f"Message is very short ({len(message)} chars). "
                f"Aim for at least {self.MIN_MESSAGE_LEN} characters to avoid spam filters."
            )

        # ── Website URL ───────────────────────────────────────────────────
        website = str(data.get('website') or data.get('url') or '').strip()
        if website and not _URL_RE.match(website):
            warnings.append(
                f"Website URL '{website}' should start with http:// or https://"
            )

        # ── Company name ──────────────────────────────────────────────────
        company = str(data.get('companyName') or data.get('company') or '').strip()
        if not company:
            warnings.append("No company name provided — company fields will be blank")

        # ── Raise if any errors ───────────────────────────────────────────
        if errors:
            raise DataValidationError(errors)

        if warnings:
            for w in warnings:
                logger.warning(f"Data validation warning: {w}")

        logger.info(
            f"Data validation passed — email={email}, "
            f"name={data.get('fullName') or data.get('firstName')}, "
            f"message_len={len(message)}"
        )
        return warnings


def validate_business_info(data: Dict[str, Any]) -> Tuple[bool, List[str], List[str]]:
    """
    Convenience wrapper.

    Returns:
        (valid: bool, errors: List[str], warnings: List[str])
    """
    validator = DataValidator()
    try:
        warnings = validator.validate(data)
        return True, [], warnings
    except DataValidationError as e:
        return False, e.errors, []
