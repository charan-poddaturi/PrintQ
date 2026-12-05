"""Constant-time string comparison that never raises on odd input.

hmac.compare_digest() raises TypeError when either str contains a non-ASCII
character. Anything a client sends (API key header, upload secret, phone
number) can contain such characters, which would turn a harmless bad guess
into an HTTP 500. Comparing UTF-8 bytes keeps the timing safety and returns
a plain False instead.
"""
import hmac


def safe_equal(a, b) -> bool:
    if a is None or b is None:
        return False
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))
