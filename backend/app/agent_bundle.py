"""The shop PC app, made for one shop.

The released app (a zip built by the "Build shop PC app" GitHub workflow) is kept here for a few hours.
For each download we copy it and add a config.ini holding this shop's address and key, so the owner
never types anything: unzip, double-click Varna.
"""
import configparser
import io
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path

import requests
from fastapi import HTTPException, Request

from app.auth import sign_agent_download
from app.config import settings

CACHE_HOURS = 6
APP_EXE = "Varna.exe"
# The app was called PrintQ before the rename. A release built then (PrintQ.exe) is still accepted, so the server can be upgraded
# before or after the new release is built, and a shop that downloads in between still gets a working app.
LEGACY_APP_EXES = ("PrintQ.exe",)
# The first app version that can start from a one-time pairing code in config.ini (audit A2). An older app would stop
# at start-up with an error on the shop PC, so the server never hands one out with a code.
MIN_PAIRING_APP_VERSION = "1.4.0"


class AppNotReady(Exception):
    pass


class AppTooOld(AppNotReady):
    """The released app is older than MIN_PAIRING_APP_VERSION (or has no VERSION.txt): the release must be rebuilt."""


def _cache_path() -> Path:
    return Path(settings.UPLOAD_DIR) / "_shop_pc_app.zip"


def _download(url: str, dest: Path) -> None:
    with requests.get(url, timeout=(10, 120), stream=True) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def _find_app_folder(names: list[str]) -> str | None:
    """'' or 'Varna-ShopPC/' - where Varna.exe (or the older PrintQ.exe) sits inside the zip - or None when it is not there."""
    for exe in (APP_EXE, *LEGACY_APP_EXES):      # the new name wins when both are in the zip
        for n in names:
            last = n.rsplit("/", 1)[-1]
            if last.lower() == exe.lower():
                return n[: len(n) - len(last)]
    return None


def base_zip(force: bool = False) -> Path:
    """The released app on disk. Re-fetched after a few hours (or at once with force); an older copy is used if GitHub is unreachable."""
    path = _cache_path()
    if not force and path.exists() and time.time() - path.stat().st_mtime < CACHE_HOURS * 3600:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(f".{os.getpid()}.part")   # two server workers must never write the same partial file
    # The release built under the new name first; the one built before the rename only if that is not there (yet).
    urls = [u for u in dict.fromkeys((settings.AGENT_APP_ZIP_URL, settings.AGENT_APP_ZIP_URL_LEGACY)) if u]
    for url in urls:
        try:
            _download(url, part)
            if not zipfile.is_zipfile(part):
                raise ValueError("the download is not a zip")
            with zipfile.ZipFile(part) as z:
                if _find_app_folder(z.namelist()) is None:
                    raise ValueError(f"the zip has no {APP_EXE}")
            os.replace(part, path)
            return path
        except Exception:
            part.unlink(missing_ok=True)
    if path.exists():
        return path
    raise AppNotReady("The shop PC app is not ready yet.")


def _can_pair(path: Path) -> bool:
    from app import agent_release   # imported here: agent_release itself reads this module's cache

    info = agent_release._read(path)
    return bool(info) and not agent_release.is_older(info["version"], MIN_PAIRING_APP_VERSION)


def pairing_capable_zip() -> Path:
    """The released app, checked to be new enough to pair itself. A kept copy that is too old is replaced at once, since
    the release may have been rebuilt less than CACHE_HOURS ago. Raises AppTooOld when the newest release is still old."""
    path = base_zip()
    if not _can_pair(path):
        path = base_zip(force=True)
        if not _can_pair(path):
            raise AppTooOld("The newest shop PC app is older than the server needs.")
    return path


def server_address(request: Request) -> str:
    """The web address the shop PC should talk to: BASE_URL when set properly, else the one the owner is using."""
    configured = (settings.BASE_URL or "").strip().rstrip("/")
    if re.fullmatch(r"https?://[A-Za-z0-9.-]+(:\d+)?", configured) and not re.search(r"localhost|127\.0\.0\.1", configured):
        return configured
    host = (request.headers.get("host") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host):
        raise HTTPException(status_code=400, detail="Bad address")
    proto = request.url.scheme
    if settings.TRUST_PROXY_HEADERS:
        forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if forwarded in ("http", "https"):
            proto = forwarded
    return f"{proto}://{host}"


APP_BEING_UPDATED = "The shop PC app is being updated. Please try again in a few hours, or tell Varna support."

# A downloaded app is usually opened within minutes, but may sit in Downloads until the next day.
ZIP_PAIRING_TTL_MINUTES = 24 * 60


def build_shop_zip(shop, server_url: str, db) -> Path:
    """A temporary zip: the released app plus this shop's config.ini. The caller deletes the file.

    The config carries a one-time pairing code (good for a day), never the shop's key: the app trades the code for its
    own key the first time it starts, so a zip that is shared by WhatsApp or email holds nothing that works for long.
    A newer download or pairing code replaces this one.
    """
    from app.auth import generate_pairing_code

    base = pairing_capable_zip()     # first: a refused download must not replace the shop's pairing code
    code, _expires = generate_pairing_code(shop, db, ttl_minutes=ZIP_PAIRING_TTL_MINUTES)
    cfg = configparser.ConfigParser()
    cfg["server"] = {"url": server_url, "pairing_code": code}
    cfg["agent"] = {"poll_interval": "5", "separator_page": "true", "auto_whatsapp": "false", "auto_collect_seconds": "1800"}
    text = io.StringIO()
    cfg.write(text)
    with zipfile.ZipFile(base) as src:
        folder = _find_app_folder(src.namelist()) or ""
        fd, tmp = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as out:
                for item in src.infolist():
                    if item.is_dir() or item.filename == f"{folder}config.ini":
                        continue
                    out.writestr(item, src.read(item), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                out.writestr(f"{folder}config.ini", text.getvalue())
        except Exception:
            os.unlink(tmp)
            raise
    return Path(tmp)


def download_link(shop_id: int) -> dict:
    """Checks the app is available (fetching it if needed) and returns the short-lived download address."""
    try:
        pairing_capable_zip()
    except AppTooOld:
        raise HTTPException(status_code=503, detail=APP_BEING_UPDATED)
    except AppNotReady:
        raise HTTPException(status_code=503, detail="The shop PC app is not ready yet. Please tell Varna support.")
    sig, exp = sign_agent_download(shop_id)
    return {"url": f"/api/agent/download/{shop_id}?exp={exp}&sig={sig}", "expires_minutes": 10}
