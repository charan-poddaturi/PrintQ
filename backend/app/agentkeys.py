"""Shop keys: the secret a shop PC sends with every request, and the separate secret for the UPI payment-SMS webhook.

Only a SHA-256 hash of each secret is stored, with the first 8 characters of the key so an owner can tell which key is
in use. A secret is shown once, when it is made. The keys are 256 random bits, so a plain fast hash is enough: there is
nothing to guess, and the hash is what the database index looks up (no timing leak, nothing to compare character by
character).
"""
import hashlib
import hmac
import secrets
from datetime import datetime

KEY_PREFIX_LEN = 8


def new_key() -> str:
    """A fresh shop PC key: 64 random hex characters."""
    return secrets.token_hex(32)


def new_webhook_secret() -> str:
    """A fresh secret for the payment-SMS forwarder: 48 random hex characters."""
    return secrets.token_hex(24)


def hash_key(key: str) -> str:
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def set_key(shop, key: str) -> None:
    """Make `key` the shop's PC key. Nothing but the hash and the first characters are kept."""
    shop.api_key_hash = hash_key(key)
    shop.api_key_prefix = str(key)[:KEY_PREFIX_LEN]
    shop.api_key_set_at = datetime.utcnow()


def clear_key(shop) -> None:
    """Take the PC key away: the PC is refused until it pairs again."""
    shop.api_key_hash = None
    shop.api_key_prefix = None
    shop.api_key_set_at = None


def find_shop(db, key: str, active_only: bool = False):
    """The shop whose PC key this is, or None. An empty key never matches a shop that has no key."""
    from app.models import Shop

    if not key:
        return None
    q = db.query(Shop).filter(Shop.api_key_hash == hash_key(key))
    if active_only:
        q = q.filter(Shop.is_active == True)  # noqa: E712 (SQLAlchemy expression)
    return q.first()


def set_webhook_secret(shop, secret: str) -> None:
    shop.webhook_secret_hash = hash_key(secret)
    shop.webhook_secret_set_at = datetime.utcnow()


def webhook_secret_ok(shop, given: str) -> bool:
    """True only when the shop has made a webhook secret and `given` is it."""
    stored = getattr(shop, "webhook_secret_hash", None)
    if not stored or not given:
        return False
    return hmac.compare_digest(stored.encode("ascii"), hash_key(given).encode("ascii"))
