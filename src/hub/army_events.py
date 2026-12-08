"""Tell Army's backends that account reports changed, so its panel refreshes over its
socket instead of waiting for its poll. Best-effort and off the request thread: a down
Army must never fail or slow a report. Carries no report data, only the event name;
Army refetches through each user's own key, which keeps the hub's visibility rules.
"renamed" carries the old and new name, "deleted" the name: Army keeps a profile's
status, accounts and history under its name, and a rename or delete from this panel
would otherwise leave them behind (a new profile of that name would inherit them)."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.request

from ..core import config
from ..core.logging import get_logger

logger = get_logger("hub.army_events")


def signature(event: str, at: int, *data: str) -> str:
    """HMAC-SHA256 of "event.at", plus a line per data item, with ARMY_SECRET; Army
    checks it with FOX_HUB_SECRET. Profile names cannot hold a newline."""
    message = "\n".join([f"{event}.{at}", *data])
    return hmac.new(config.ARMY_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()


def _post(url: str, body: bytes) -> None:
    try:
        # Named, as in platform_auth: Cloudflare in front of Army answers 403 (error
        # 1010) to Python-urllib's default User-Agent, and Army then only polls.
        headers = {"Content-Type": "application/json", "User-Agent": "FoxProfile-Hub"}
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        urllib.request.urlopen(request, timeout=5).close()
    except Exception as e:  # noqa: BLE001 - any failure only costs Army its instant refresh
        logger.info("Army webhook %s failed: %s", url, e)


def notify(event: str, *data: str) -> None:
    if not config.ARMY_SECRET or not config.ARMY_WEBHOOK_URLS:
        return
    at = int(time.time())
    payload = {"evento": event, "at": at, "firma": signature(event, at, *data)}
    body = json.dumps(payload | ({"datos": list(data)} if data else {})).encode()
    for url in config.ARMY_WEBHOOK_URLS:
        threading.Thread(target=_post, args=(url, body), daemon=True).start()
