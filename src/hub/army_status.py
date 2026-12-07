"""Profile statuses set in Army's panel (Review, Code...), mirrored here so that
someone without admin cannot open a flagged profile from Fox's panel either (Army
blocks it in its own). Army pushes each change, and the whole list every few
minutes, signed with ARMY_SECRET (FOX_HUB_SECRET there): HMAC-SHA256 of the raw body."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pathlib
import threading
import time

from ..core import config
from ..services.profile.reports import STATUSES

# Older than this is a replayed push, not clock skew.
WINDOW = 300

_lock = threading.Lock()


def _path() -> pathlib.Path:
    return pathlib.Path(config.PROFILES_FILE).with_name("army_status.json")


def _load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def valid(body: bytes, signature: str, at: float) -> bool:
    if not config.ARMY_SECRET or abs(time.time() - at) > WINDOW:
        return False
    expected = hmac.new(config.ARMY_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def save(items: list[dict], full: bool) -> None:
    """items: {"perfil", "estado" (None = cleared), "at" (Army's updatedAt, seconds)}.
    A full push replaces the copy, so renamed or deleted profiles drop out."""
    with _lock:
        data = {} if full else _load()
        for item in items:
            status = item.get("estado")
            data[str(item["perfil"])] = {
                "estado": status if status in STATUSES else None,
                "at": float(item.get("at") or 0),
            }
        tmp = _path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, _path())


def blocking(pm, profile) -> str | None:
    """The status that keeps non-admins out: Army's, or the newest browser report if
    later (what Army's panel shows). Without Army linked, nothing blocks."""
    if not config.ARMY_SECRET:
        return None
    army = _load().get(profile.name, {})
    status, at = army.get("estado"), army.get("at", 0)
    latest = max(pm.reports.list(profile.uid), key=lambda r: r["reported_at"], default=None)
    if latest and latest["reported_at"] > at:
        status = latest["status"]
    return status or None
