"""Profile statuses set in Army's panel (Review, Code...), mirrored here so that
someone without admin cannot open a flagged profile from Fox's panel either (Army
blocks it in its own). A status covers the whole profile, or only some of its
networks ("redes"): then the profile opens and those networks stay closed inside
it (services/browser/netblock.py). Army pushes each change, and the whole list
every few minutes, signed with ARMY_SECRET (FOX_HUB_SECRET there): HMAC-SHA256 of
the raw body."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import pathlib
import threading
import time

from ..core import config
from ..services.browser.netblock import DOMAINS
from ..services.profile.reports import STATUSES

logger = logging.getLogger(__name__)

# Older than this is a replayed push, not clock skew.
WINDOW = 300
# A full push was read from Army's database a moment before it arrives: a single
# change received this recently may be newer than it, so the full push keeps it.
# shortcut: fixed 30 s; raise it if Army ever takes longer to read and send the list.
FRESH = 30

_lock = threading.Lock()


def _path() -> pathlib.Path:
    return pathlib.Path(config.PROFILES_FILE).with_name("army_status.json")


def load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def valid(body: bytes, signature: str, at: float) -> bool:
    if not config.ARMY_SECRET or abs(time.time() - at) > WINDOW:
        return False
    expected = hmac.new(config.ARMY_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _whole(entry: dict) -> bool:
    return bool(entry.get("estado")) and not entry.get("redes")


def save(items: list[dict], full: bool) -> list[str]:
    """items: {"perfil", "estado" (None = cleared), "at" (Army's updatedAt, seconds),
    "redes" (the networks it covers; none = the whole profile)}. A full push replaces
    the copy, so renamed or deleted profiles drop out, except single changes received
    in the last FRESH seconds. "recv" is the hub's clock: Army's "at" does not move
    when a rename moves a status. Returns the profiles closed whole just now."""
    now = time.time()
    with _lock:
        old = load()
        data = {} if full else dict(old)
        for item in items:
            status = item.get("estado")
            data[str(item["perfil"])] = {
                "estado": status if status in STATUSES else None,
                "redes": [r for r in item.get("redes") or [] if r in DOMAINS],
                "at": float(item.get("at") or 0),
            } | ({} if full else {"recv": now})
        if full:
            data |= {n: v for n, v in old.items() if now - v.get("recv", 0) < FRESH}
        tmp = _path().with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, _path())
    return [n for n, v in data.items() if _whole(v) and not _whole(old.get(n, {}))]


def blocks(pm, profile, mirror: dict | None = None) -> tuple[str | None, dict[str, str]]:
    """What a non-admin cannot use: (the status that keeps them out of the whole
    profile, {platform: status} of the networks closed inside it). Army's status
    covers the whole profile or its "redes"; a browser report newer than it closes
    its own network. Without Army linked, nothing. `mirror`: load()'s, read once for
    a whole list."""
    if not config.ARMY_SECRET:
        return None, {}
    army = (load() if mirror is None else mirror).get(profile.name, {})
    status, at = army.get("estado"), army.get("at", 0)
    if _whole(army):
        return status, {}
    closed = dict.fromkeys(army.get("redes") or [], status) if status else {}
    for report in sorted(pm.reports.list(profile.uid), key=lambda r: r["reported_at"]):
        if report["reported_at"] > at and report["platform"] in DOMAINS:
            closed[report["platform"]] = report["status"]
    return None, closed


def close_flagged(bl, store, flagged: list[str]) -> list[str]:
    """Stop those just `flagged` (save()'s) that a non-admin has open: they could not
    open them any more, but a session already open went on until they closed it. As
    the panel's Stop: the agent uploads the profile, then lets it go. Only once: a
    second stop while it uploads would make the agent free it before the upload."""
    stopped = []
    for name in sorted(bl.running_profile_names() & set(flagged)):
        if not _admin(bl, store, name):
            bl.stop_profile(name)
            stopped.append(name)
    return stopped


def _admin(bl, store, name: str) -> bool:
    return store.users.get(bl.holder(name), {}).get("role") == "admin"


def push_networks(bl, store, pm, names: set[str], mirror: dict | None = None) -> None:
    """Send each of `names` that a non-admin has open its closed networks when they
    changed: a status or a report arriving while it is open closes those tabs at
    once. In the background: the agent answers on its next poll."""
    mirror = load() if mirror is None else mirror
    for name in sorted(bl.running_profile_names() & names):
        profile = pm.profiles.get(name)
        if profile is None or _admin(bl, store, name):
            continue
        closed = blocks(pm, profile, mirror)[1]
        # Unknown = none: a launch with some closed gets them again once (harmless).
        if closed != bl.closed_networks.get(name, {}):
            threading.Thread(target=_send, args=(bl, name, closed), daemon=True).start()


def _send(bl, name: str, closed: dict[str, str]) -> None:
    try:
        bl.control(name, "block", {"blocked": closed}, timeout=20)
    except Exception as e:  # PC offline or an older agent: the next push or launch retries
        logger.info("[army] networks not sent to %s: %s", name, e)
        return
    bl.closed_networks[name] = closed
