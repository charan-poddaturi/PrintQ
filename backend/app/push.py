"""
"Your print is ready" buzz on the customer's phone (Web Push).

Nothing to set up: the server's signing key is derived from SECRET_KEY, so it stays the same across
restarts and workers without anything to configure or store.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import webpush

from app.config import settings

log = logging.getLogger("printq.push")

# Only real browser push services. The address comes from the customer's phone, so without this list
# anyone could make our server call any address.
_PUSH_HOSTS = ("fcm.googleapis.com", "push.services.mozilla.com", "web.push.apple.com", "notify.windows.com")
# Strict shape: no user@host, no backslashes, no odd ports (URL parsers disagree about those).
_ENDPOINT = re.compile(r"https://[a-zA-Z0-9.-]+(?::443)?/[A-Za-z0-9._~:/?=&%+!$'()*,;@\[\]-]*")
_KEY = re.compile(r"[A-Za-z0-9_\-+/=]{1,200}")
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551

_MESSAGES = {
    "en": ("✅ Your print is ready", "Token {token}: collect it at {shop}"),
    "te": ("✅ మీ ప్రింట్ సిద్ధంగా ఉంది", "టోకెన్ {token}: {shop} దగ్గర తీసుకోండి"),
    "hi": ("✅ आपका प्रिंट तैयार है", "टोकन {token}: {shop} से ले लीजिए"),
}


_DELIVERY_MESSAGES = {
    "en": ("🛵 Your print is on its way", "Token {token} from {shop}. Have your handover code ready."),
    "te": ("🛵 మీ ప్రింట్ మీ దగ్గరకు వస్తోంది", "టోకెన్ {token}, {shop} నుండి. మీ హ్యాండోవర్ కోడ్ సిద్ధంగా ఉంచండి."),
    "hi": ("🛵 आपका प्रिंट रास्ते में है", "टोकन {token}, {shop} से। अपना हैंडओवर कोड तैयार रखें।"),
}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _private_number() -> int:
    seed = hmac.new(settings.SECRET_KEY.encode(), b"printq-web-push-v1", hashlib.sha256).digest()
    return int.from_bytes(seed, "big") % (_P256_ORDER - 1) + 1


def public_key() -> str:
    key = ec.derive_private_key(_private_number(), ec.SECP256R1()).public_key()
    return _b64(key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


def clean_subscription(raw) -> dict | None:
    """The browser's subscription, reduced to what we need; None if it is not from a real push service."""
    if not isinstance(raw, dict):
        return None
    endpoint, keys = raw.get("endpoint"), raw.get("keys")
    if not isinstance(endpoint, str) or len(endpoint) > 1000 or not isinstance(keys, dict):
        return None
    if not _ENDPOINT.fullmatch(endpoint):
        return None
    host = (urlsplit(endpoint).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in _PUSH_HOSTS):
        return None
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not all(isinstance(k, str) and _KEY.fullmatch(k) for k in (p256dh, auth)):
        return None
    return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}


def _contact() -> str:
    email = (os.getenv("ADMIN_EMAIL") or "").strip()
    if email:
        return f"mailto:{email}"
    base = settings.BASE_URL or ""
    return base if base.startswith("https://") else "mailto:admin@example.com"


def _send(subscription: str, token: str, shop_name: str, shop_slug: str, delivery: bool = False) -> None:
    try:
        sub = json.loads(subscription)
        messages = _DELIVERY_MESSAGES if delivery else _MESSAGES
        title, body = messages.get(sub.get("lang"), messages["en"])
        webpush(
            subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
            data=json.dumps({
                "title": title,
                "body": body.format(token=token, shop=shop_name),
                "url": f"/s/{shop_slug}",
                "tag": f"printq-{shop_slug}-{token}",
            }),
            vapid_private_key=_b64(_private_number().to_bytes(32, "big")),
            vapid_claims={"sub": _contact()},
            ttl=3600,
            timeout=10,
            headers={"Urgency": "high"},
        )
    except Exception as exc:  # a failed buzz must never affect the order
        log.warning("Ready notification for token %s failed: %s", token, type(exc).__name__)


def notify_ready(job, shop, old_status: str | None) -> None:
    """Call after commit. Buzzes only on a real change, without delaying the request.

    A pick-up order buzzes when it is ready to collect. A delivery order is not "ready to collect" when it is printed:
    it buzzes when it leaves the shop (out for delivery)."""
    delivery = bool(getattr(job, "is_delivery", False))
    target_status = "out_for_delivery" if delivery else "ready"
    if job.status != target_status or old_status == target_status or not job.push_subscription:
        return
    threading.Thread(
        target=_send, args=(job.push_subscription, job.token, shop.name, shop.slug, delivery), daemon=True
    ).start()
