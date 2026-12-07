import hashlib
import hmac
import json
import time
from types import SimpleNamespace

from src.core import config
from src.hub import army_status
from tests import test_hub
from tests.test_hub import _login

hub = test_hub.hub
SECRET = "army-secret"


def _push(client, estados, full=False, at=None, secret=SECRET):
    body = json.dumps({"at": at or time.time(), "full": full, "estados": estados}).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/api/v1/hub/army-statuses",
        content=body,
        headers={"X-Army-Signature": signature, "Content-Type": "application/json"},
    )


def test_army_status_keeps_operators_out_until_cleared(hub, monkeypatch):
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    client, container, admin = hub
    ana = _login(client, "ana", "anaanaanaana")
    client.post("/api/v1/profiles", json={"name": "shop"}, headers=ana)
    container.browser_launcher.touch("ana", set())
    launch = "/api/v1/browser/shop/launch?wait=false"

    assert (
        _push(client, [{"perfil": "shop", "estado": "codigo"}], secret="wrong").status_code == 401
    )
    assert (
        _push(client, [{"perfil": "shop", "estado": "codigo"}], at=time.time() - 3600).status_code
        == 401
    )
    assert (
        _push(client, [{"perfil": "shop", "estado": "codigo", "at": time.time()}]).status_code
        == 204
    )

    assert client.post(launch, headers=ana).status_code == 403
    # An admin still opens it (409 only because the admin has no agent online).
    assert client.post(launch, headers=admin).status_code == 409
    # The panel greys out Launch for whoever the hub would refuse.
    assert _blocked(client, ana) == {"shop": "codigo"}
    assert _blocked(client, admin)["shop"] is None

    assert _push(client, [{"perfil": "shop", "estado": None, "at": time.time()}]).status_code == 204
    assert _blocked(client, ana) == {"shop": None}
    assert client.post(launch, headers=ana).status_code == 202


def _blocked(client, who):
    profiles = client.get("/api/v1/profiles", headers=who).json()["profiles"]
    return {p["name"]: p["blocked"] for p in profiles}


def test_flagging_an_open_profile_stops_it_unless_an_admin_has_it(hub, monkeypatch):
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    client, container, admin = hub
    bl = container.browser_launcher
    ana = _login(client, "ana", "anaanaanaana")
    for name in ("shop", "spare", "kept"):
        client.post("/api/v1/profiles", json={"name": name}, headers=ana)
    opens = (("ana", ana, "shop"), ("ana", ana, "spare"), ("admin@example.com", admin, "kept"))
    for user, who, name in opens:
        bl.touch(user, set())
        assert (
            client.post(f"/api/v1/browser/{name}/launch?wait=false", headers=who).status_code == 202
        )
        assert bl.next_command(user)["profile"]["name"] == name  # taken by the agent

    flag = [{"perfil": n, "estado": "codigo", "at": time.time()} for n in ("shop", "kept")]
    assert _push(client, flag).status_code == 204
    assert bl.next_command("ana") == {"op": "stop", "name": "shop"}
    assert bl.next_command("ana") is None  # "spare" is not flagged
    assert bl.next_command("admin@example.com") is None  # an admin may keep it open
    # Army's full list every few minutes asks no second stop while "shop" uploads.
    assert _push(client, flag, full=True).status_code == 204
    assert bl.next_command("ana") is None


def test_newest_of_army_status_and_browser_report_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    now = time.time()
    profile = SimpleNamespace(name="shop", uid="u1")

    def pm(*reports):
        return SimpleNamespace(reports=SimpleNamespace(list=lambda uid: list(reports)))

    report = {"status": "videoselfie", "reported_at": now}
    assert army_status.blocking(pm(report), profile) == "videoselfie"
    army_status.save([{"perfil": "shop", "estado": None, "at": now + 1}], full=False)
    assert army_status.blocking(pm(report), profile) is None
    # A full push replaces the copy: "shop" is gone, so the report counts again.
    army_status.save([{"perfil": "other", "estado": "codigo", "at": now + 1}], full=True)
    assert army_status.blocking(pm(report), profile) == "videoselfie"
    # Without Army linked nothing blocks.
    monkeypatch.setattr(config, "ARMY_SECRET", "")
    assert army_status.blocking(pm(report), profile) is None
