"""Lightweight admin alerting (Telegram Bot API and/or HTTP webhook; zero paid SaaS).

Checks & fires cooldown-guarded alerts on:
  - 500 server errors
  - Shop agent offline > AGENT_OFFLINE_ALERT_MINUTES (default 10m)
  - Disk usage >= DISK_ALERT_PCT (default 80%)
  - Failed DB backup (via alert_backup_failed)
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Callable, Optional

import requests
from sqlalchemy.orm import Session

from app.config import settings

logger = logging.getLogger("printq.alerts")

_ALERT_LOCK = threading.Lock()
_LAST_SENT: dict[str, float] = {}


def send_admin_alert(
    alert_key: str,
    title: str,
    detail: str,
    cooldown_sec: int = 900,
    sender: Optional[Callable[[str], None]] = None,
) -> bool:
    """Send an alert to admin phone (Telegram or webhook) with cooldown deduplication."""
    now = time.monotonic()
    with _ALERT_LOCK:
        prev = _LAST_SENT.get(alert_key, 0.0)
        if cooldown_sec > 0 and prev and (now - prev) < cooldown_sec:
            return False
        _LAST_SENT[alert_key] = now

    text = f"[PrintQ ALERT] {title}\n{detail}"
    logger.error("ADMIN_ALERT key=%s title=%s detail=%s", alert_key, title, detail)

    if sender is not None:
        sender(text)
        return True

    sent = False
    if settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": settings.TELEGRAM_CHAT_ID, "text": text},
                timeout=8,
            )
            sent = sent or r.ok
        except Exception as exc:
            logger.warning("Telegram alert delivery failed: %s", exc)

    if settings.ALERT_WEBHOOK_URL:
        try:
            r = requests.post(
                settings.ALERT_WEBHOOK_URL,
                json={"alert_key": alert_key, "title": title, "detail": detail, "text": text},
                timeout=8,
            )
            sent = sent or r.ok
        except Exception as exc:
            logger.warning("Webhook alert delivery failed: %s", exc)

    return sent


def evaluate_health_alerts(
    db: Session,
    upload_dir: Optional[str] = None,
    disk_usage_fn=shutil.disk_usage,
    sender: Optional[Callable[[str], None]] = None,
) -> list[str]:
    """Inspect agent heartbeats and disk usage; return triggered alert keys."""
    from app.models import AgentHeartbeat, Shop

    triggered: list[str] = []

    # 1. Disk usage >= DISK_ALERT_PCT
    target_dir = upload_dir or settings.UPLOAD_DIR or "."
    try:
        du = disk_usage_fn(target_dir)
        pct = (du.used / du.total) * 100.0 if du.total > 0 else 0.0
        if pct >= float(settings.DISK_ALERT_PCT):
            key = "disk_high"
            if send_admin_alert(
                key,
                f"Disk usage at {pct:.1f}%",
                f"Path {target_dir}: {du.used}/{du.total} bytes used (threshold {settings.DISK_ALERT_PCT}%)",
                sender=sender,
            ):
                triggered.append(key)
    except Exception as exc:
        logger.debug("Disk usage check skipped: %s", exc)

    # 2. Agent offline > AGENT_OFFLINE_ALERT_MINUTES
    cutoff = datetime.utcnow() - timedelta(minutes=int(settings.AGENT_OFFLINE_ALERT_MINUTES))
    stale_hbs = (
        db.query(AgentHeartbeat, Shop)
        .join(Shop, AgentHeartbeat.shop_id == Shop.id)
        .filter(Shop.is_active == True, AgentHeartbeat.last_seen < cutoff)
        .all()
    )
    for hb, shop in stale_hbs:
        key = f"agent_offline_{shop.id}"
        mins = int((datetime.utcnow() - hb.last_seen).total_seconds() // 60)
        if send_admin_alert(
            key,
            f"Shop agent offline ({shop.name})",
            f"Shop /{shop.slug} last heartbeat {mins}m ago (threshold {settings.AGENT_OFFLINE_ALERT_MINUTES}m)",
            sender=sender,
        ):
            triggered.append(key)

    return triggered
