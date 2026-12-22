"""Which version of the shop PC app is the newest, and which shops still run an older one (audit H6).

The "Build shop PC app" workflow puts VERSION.txt (version, SHA-256 of PrintQ.exe, build time) inside the zip it
publishes. The server already keeps that zip (agent_bundle), so it reads the newest version from there: nothing to
configure, nothing to keep in step by hand, and no network call while a dashboard is open.

A release built before VERSION.txt existed simply means "unknown": nobody gets a notice and nothing breaks.
"""
import re
import threading
import zipfile
from pathlib import Path

from app import agent_bundle
from app.config import settings

VERSION_FILE = "VERSION.txt"
_VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_BUILT_RE = re.compile(r"^[0-9T:\-Z.+]{1,32}$")

_lock = threading.Lock()
_cache: dict = {"key": None, "info": None}


def parse_version(text) -> tuple | None:
    """'1.10.0' -> (1, 10, 0); anything that is not plain dotted numbers -> None."""
    t = str(text or "").strip()
    if not _VERSION_RE.match(t):
        return None
    return tuple(int(x) for x in t.split("."))


def _padded(v: tuple) -> tuple:
    return v + (0,) * (4 - len(v))


def is_older(current, latest) -> bool:
    a, b = parse_version(current), parse_version(latest)
    return bool(a and b and _padded(a) < _padded(b))


def _read(path: Path) -> dict | None:
    try:
        with zipfile.ZipFile(path) as z:
            name = next((n for n in z.namelist() if n.rsplit("/", 1)[-1].lower() == VERSION_FILE.lower()), None)
            if not name or z.getinfo(name).file_size > 4096:
                return None
            text = z.read(name).decode("utf-8", "replace")
    except (OSError, zipfile.BadZipFile, KeyError):
        return None
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip().lower()] = value.strip()
    version = fields.get("version", "")
    if parse_version(version) is None:
        return None
    sha = fields.get("sha256", "").lower()
    built = fields.get("built", "")
    return {
        "version": version,
        "sha256": sha if _SHA_RE.match(sha) else None,
        "built": built if _BUILT_RE.match(built) else None,
    }


def latest_release() -> dict | None:
    """{'version', 'sha256', 'built'} of the app the server hands out, or None when that is not known.
    Reads the kept zip only when it changed on disk, never the network."""
    path = agent_bundle._cache_path()
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _lock:
        if _cache["key"] != key:
            _cache["key"], _cache["info"] = key, _read(path)
        return _cache["info"]


def update_for(current_version) -> dict | None:
    """A notice for a shop whose PC runs an older app than the newest release; None when it is up to date,
    ahead, or when either version is unknown."""
    latest = latest_release()
    if not latest or not is_older(current_version, latest["version"]):
        return None
    return {"latest": latest["version"], "current": str(current_version).strip(), "sha256": latest["sha256"]}


def refresh() -> bool:
    """Fetch the newest app when the kept copy is old (agent_bundle decides how old). Only on a real server:
    tests and development machines never download it. Never raises."""
    if (settings.APP_ENV or "").strip().lower() != "production":
        return False
    try:
        agent_bundle.base_zip()
        return True
    except Exception:
        return False
