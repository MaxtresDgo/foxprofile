"""A network closed for whoever opens the profile (services/browser/netblock.py), in
the real runner: the hub's list at launch, then its "block" action while open."""

from __future__ import annotations

import json
import time

import pytest

from chrome_engine.release import host_os
from chrome_engine.tests.test_runner import Runner, control
from src.services.browser import label, session

pytestmark = pytest.mark.browser

REVIEW = "Facebook de este perfil está en Revisión"
CODE = "Facebook de este perfil está en Código de teléfono/SMS/WhatsApp"
DISABLED = "Facebook de este perfil está en Inhabilitado"


def _titles(port: int, token: str) -> list[str]:
    return [t["title"] for t in control(port, token, "tabs")["tabs"]]


def _soon(port: int, token: str, ok) -> list[str]:
    """The titles once ok(titles) holds: a reloaded tab gets its title a moment later."""
    for _ in range(50):
        titles = _titles(port, token)
        if ok(titles):
            return titles
        time.sleep(0.1)
    return titles


def test_closed_network_shows_why_and_the_rest_keeps_working(
    chrome_exe, tmp_path, origin_url, monkeypatch
):
    monkeypatch.setenv(
        label.LABEL_ENV, json.dumps({"lang": "es", "blocked": {"facebook": "videoselfie"}})
    )
    (tmp_path / "dana").mkdir()
    session.save(
        str(tmp_path / "dana"), ["https://www.facebook.com/checkpoint", origin_url + "/one"]
    )
    runner = Runner(tmp_path, "dana", "None", host_os(), "", "")
    try:
        runner.wait_for("BROWSER_STARTED", timeout=90)
        line = next(x for x in runner.log if x.startswith("CONTROL:"))
        _, port, token = line.split(":", 2)
        port = int(port)

        # The saved Facebook tab shows why; the other one loads.
        titles = _titles(port, token)
        assert REVIEW in titles and "page /one" in titles

        # Facebook's address typed in another tab, or Messenger: the same page.
        control(port, token, "tab_select", index=titles.index("page /one"))
        assert control(port, token, "navigate", url="https://m.facebook.com/")["title"] == REVIEW
        assert control(port, token, "navigate", url="https://www.messenger.com/")["title"] == REVIEW
        control(port, token, "navigate", url=origin_url + "/two")

        # Released while open: the notice reloads into Facebook by itself.
        assert control(port, token, "block", blocked={}) == {"blocked": [], "closed": 0}
        assert REVIEW not in _soon(port, token, lambda t: REVIEW not in t)

        # Closed again with another status while open: its tabs close and one says
        # why; the rest stays.
        result = control(port, token, "block", blocked={"facebook": "codigo"})
        assert result["closed"] >= 1
        titles = _soon(port, token, lambda t: CODE in t)
        assert titles.count(CODE) == 1
        assert REVIEW not in titles and "page /two" in titles

        # Its status changes while closed: the notice says the new one by itself.
        assert control(port, token, "block", blocked={"facebook": "inhabilitado"})["closed"] == 0
        titles = _soon(port, token, lambda t: DISABLED in t)
        assert DISABLED in titles and CODE not in titles and "page /two" in titles
    finally:
        runner.stop()
