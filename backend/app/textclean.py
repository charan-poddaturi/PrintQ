"""Small helpers that tidy text typed by people before it is stored."""
import re
import unicodedata

# control characters, plus the invisible "right-to-left override" family used to disguise text
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean_text(value, max_len: int) -> str:
    """Turn control characters into spaces, collapse runs of whitespace, trim, and cut to max_len."""
    return " ".join(_CONTROL.sub(" ", str(value)).split())[:max_len]


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(value) -> str | None:
    """Lower-cased, trimmed email if it looks valid (and is at most 120 characters), else None."""
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    return email if len(email) <= 120 and _EMAIL.match(email) else None


def normalize_phone(raw) -> str:
    """The 10-digit Indian mobile number inside what was typed (drops +91 / 91 / a leading 0, spaces and dashes), or ''."""
    digits = "".join(str(unicodedata.digit(ch, 0)) if not ch.isascii() else ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""
