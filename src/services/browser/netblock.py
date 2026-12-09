"""Networks closed inside an open profile (Army's status for one network, or a
report from the browser): their pages show why instead of loading, and the rest
of the profile keeps working. Only top-level pages are stopped, never what other
sites load from them (Instagram loads parts of itself from Facebook).

Playwright's routing never sees the hops of a redirect and turns the HTTP cache
off while on, so: routing only while something is closed, and any page that
still lands on a closed network (a redirect, Back from the page cache) is sent
again through it."""

from __future__ import annotations

import asyncio
import contextlib
import html
import re
from typing import Any
from urllib.parse import urlparse

from ...core.strings import get_string

# The report popup's platforms and domains (src/web/account-report/popup.js), plus
# Messenger: it is the Facebook account too.
DOMAINS: dict[str, tuple[str, ...]] = {
    "facebook": ("facebook.com", "messenger.com"),
    "instagram": ("instagram.com",),
    "tiktok": ("tiktok.com",),
    "x": ("x.com", "twitter.com"),
    "gmail": ("mail.google.com", "accounts.google.com", "myaccount.google.com"),
    "hotmail": (
        "outlook.live.com",
        "outlook.office.com",
        "outlook.office365.com",
        "login.live.com",
        "login.microsoftonline.com",
    ),
}
NAMES = {
    "facebook": "Facebook",
    "instagram": "Instagram",
    "tiktok": "TikTok",
    "x": "X",
    "gmail": "Gmail",
    "hotmail": "Outlook",
}


def platform_of(url: str) -> str | None:
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    for platform, domains in DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return platform
    return None


def _without_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def page_html(platform: str, status: str) -> str:
    title = get_string(
        "netblock_title",
        platform=NAMES.get(platform, platform),
        status=get_string(f"status_{status}"),
    )
    body = get_string("netblock_body")
    title, body = html.escape(title), html.escape(body)
    return (
        "<!doctype html><html data-fox-blocked><head><meta charset='utf-8'>"
        # without it a phone profile lays the page out 980px wide and shrinks the text
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title><style>"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#14121c;color:#f2f0f7;font:19px/1.55 system-ui,sans-serif}"
        "main{max-width:36rem;margin:1.25rem;padding:2rem;border-radius:16px;background:#221e30;"
        "border:1px solid #5b3fa8}h1{font-size:1.6rem;line-height:1.3;margin:0 0 1rem}"
        "p{margin:0;color:#cfc9de}"
        f"</style></head><body><main><h1>{title}</h1><p>{body}</p></main></body></html>"
    )


def _top_level(request: Any) -> bool:
    if not request.is_navigation_request():
        return False
    try:
        return request.frame.parent_frame is None
    except Exception:  # a popup's first page: its frame does not exist yet
        return True


class NetBlock:
    """One per browser context: set() closes networks and reopens them."""

    def __init__(self, context: Any) -> None:
        self._context = context
        self.blocked: dict[str, str] = {}
        self._pattern: re.Pattern | None = None
        # Per page, the closed-network URL its next navigation shows our page for.
        self._ours: dict[Any, str] = {}
        for page in context.pages:
            self._watch(page)
        context.on("page", self._watch)

    def _watch(self, page: Any) -> None:
        page.on("framenavigated", lambda frame: self._landed(page, frame))
        page.on("close", lambda _: self._ours.pop(page, None))

    async def set(self, blocked: dict[str, str]) -> dict:
        """Close these networks ({platform: status}) and reopen the rest. The tabs
        open on a network that was not closed before close, and one tab shows why."""
        blocked = {p: s for p, s in (blocked or {}).items() if p in DOMAINS}
        old, self.blocked = self.blocked, blocked
        new = blocked.keys() - old.keys()
        # Released, or closed with another status: tabs on it show the notice.
        changed = {p for p in old if old[p] != blocked.get(p)}
        if self._pattern is not None:
            await self._context.unroute(self._pattern, self._route)
            self._pattern = None
        if blocked:
            hosts = "|".join(re.escape(d) for p in sorted(blocked) for d in DOMAINS[p])
            self._pattern = re.compile(rf"^https?://([^/?#]*\.)?({hosts})(:\d+)?([/?#]|$)")
            await self._context.route(self._pattern, self._route)
        closing = [
            p for p in self._context.pages if not p.is_closed() and platform_of(p.url) in new
        ]
        if closing:
            # The why first: closing the last tab would end the session.
            shown = await self._context.new_page()
            with contextlib.suppress(Exception):
                await shown.goto(_without_fragment(closing[0].url), wait_until="commit")
            for page in closing:
                with contextlib.suppress(Exception):
                    await page.close()
        # Reloaded, they open the network again or say the new status by themselves.
        for page in self._context.pages:
            if not page.is_closed() and platform_of(page.url) in changed:
                with contextlib.suppress(Exception):
                    await page.reload(wait_until="commit")
        return {"blocked": sorted(blocked), "closed": len(closing)}

    async def _route(self, route: Any) -> None:
        request = route.request
        platform = platform_of(request.url)
        if platform in self.blocked and _top_level(request):
            with contextlib.suppress(Exception):  # no frame yet: _landed sends it once more
                self._ours[request.frame.page] = _without_fragment(request.url)
            await route.fulfill(
                status=200,
                content_type="text/html; charset=utf-8",
                body=page_html(platform, self.blocked[platform]),
            )
        else:
            await route.fallback()

    def _landed(self, page: Any, frame: Any) -> None:
        if frame.parent_frame is not None or platform_of(frame.url) not in self.blocked:
            return
        url = _without_fragment(frame.url)
        if self._ours.pop(page, None) == url:
            return
        # Not through the route: send it again, in place of this history entry so
        # Back does not return to it. A route always answers that navigation.
        asyncio.ensure_future(self._again(page, url))

    @staticmethod
    async def _again(page: Any, url: str) -> None:
        with contextlib.suppress(Exception):  # it navigated again or closed meanwhile
            await page.evaluate("url => location.replace(url)", url)
