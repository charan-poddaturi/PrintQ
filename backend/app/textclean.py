"""Small helpers that tidy text typed by people before it is stored."""
import re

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
