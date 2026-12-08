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


def test_reports_close_their_network_until_army_decides_later(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    now = time.time()
    profile = SimpleNamespace(name="shop", uid="u1")

    def pm(*reports):
        return SimpleNamespace(reports=SimpleNamespace(list=lambda uid: list(reports)))

    fb = {"platform": "facebook", "status": "videoselfie", "reported_at": now}
    ig = {"platform": "instagram", "status": "codigo", "reported_at": now - 5}
    # A report closes its own network, not the profile.
    assert army_status.blocks(pm(fb, ig), profile) == (
        None,
        {"facebook": "videoselfie", "instagram": "codigo"},
    )
    # Army saving later (here: Facebook only) supersedes the reports.
    redes = {"perfil": "shop", "estado": "codigo", "redes": ["facebook", "bogus"], "at": now + 1}
    army_status.save([redes], full=False)
    assert army_status.blocks(pm(fb, ig), profile) == (None, {"facebook": "codigo"})
    # A status without networks keeps them out of the whole profile.
    army_status.save([{"perfil": "shop", "estado": "suspendido", "at": now + 2}], full=False)
    assert army_status.blocks(pm(fb), profile) == ("suspendido", {})
    army_status.save([{"perfil": "shop", "estado": None, "at": now + 3}], full=False)
    assert army_status.blocks(pm(fb), profile) == (None, {})
    # A full push replaces the copy: "shop" is gone, so the report counts again
    # (once its single push is older than FRESH).
    monkeypatch.setattr(army_status, "FRESH", 0)
    army_status.save([{"perfil": "other", "estado": "codigo", "at": now + 1}], full=True)
    assert army_status.blocks(pm(fb), profile) == (None, {"facebook": "videoselfie"})
    # Without Army linked nothing blocks.
    monkeypatch.setattr(config, "ARMY_SECRET", "")
    assert army_status.blocks(pm(fb), profile) == (None, {})


def _command(bl, user):
    """The next command queued for `user`'s agent; push_networks queues from a thread."""
    for _ in range(100):
        if command := bl.next_command(user):
            return command
        time.sleep(0.02)
    return None


def _ack(bl, user, command):
    """Answer as the agent would and wait until the hub took it as delivered."""
    bl.answer(user, command["id"], {"ok": True, "result": {}})
    for _ in range(100):
        if bl.closed_networks.get(command["name"]) == command["params"]["blocked"]:
            return
        time.sleep(0.02)
    raise AssertionError("the hub did not record the delivery")


def test_closed_networks_reach_the_open_browser_but_the_profile_opens(hub, monkeypatch):
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    client, container, admin = hub
    bl = container.browser_launcher
    ana = _login(client, "ana", "anaanaanaana")
    client.post("/api/v1/profiles", json={"name": "shop"}, headers=ana)
    fb_only = [
        {"perfil": "shop", "estado": "videoselfie", "redes": ["facebook"], "at": time.time()}
    ]
    assert _push(client, fb_only).status_code == 204

    # Facebook only: the operator still opens it, and the browser starts with it closed.
    assert _blocked(client, ana) == {"shop": None}
    bl.touch("ana", set())
    assert client.post("/api/v1/browser/shop/launch?wait=false", headers=ana).status_code == 202
    launch = bl.next_command("ana")
    assert launch["details"]["blocked"] == {"facebook": "videoselfie"}

    # Army adds Instagram while it is open: the browser gets the new list.
    both = [{**fb_only[0], "redes": ["facebook", "instagram"], "at": time.time()}]
    assert _push(client, both).status_code == 204
    command = _command(bl, "ana")
    assert (command["op"], command["action"]) == ("control", "block")
    assert command["params"] == {"blocked": {"facebook": "videoselfie", "instagram": "videoselfie"}}
    _ack(bl, "ana", command)

    # Released in Army: nothing closed any more.
    assert _push(client, [{"perfil": "shop", "estado": None, "at": time.time()}]).status_code == 204
    command = _command(bl, "ana")
    assert command["params"] == {"blocked": {}}
    _ack(bl, "ana", command)

    # The operator reports X from the browser: X closes there at once.
    report = {"request_id": "a" * 32, "platform": "x", "status": "videoselfie"}
    assert client.post("/api/v1/profiles/shop/account-reports", json=report, headers=ana).is_success
    command = _command(bl, "ana")
    assert command["params"] == {"blocked": {"x": "videoselfie"}}
    _ack(bl, "ana", command)


def test_an_admin_launch_closes_no_network(hub, monkeypatch):
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    client, container, admin = hub
    bl = container.browser_launcher
    client.post("/api/v1/profiles", json={"name": "shop"}, headers=admin)
    redes = [{"perfil": "shop", "estado": "codigo", "redes": ["facebook"], "at": time.time()}]
    assert _push(client, redes).status_code == 204
    bl.touch("admin@example.com", set())
    assert client.post("/api/v1/browser/shop/launch?wait=false", headers=admin).status_code == 202
    assert bl.next_command("admin@example.com")["details"]["blocked"] == {}
    assert _push(client, redes).status_code == 204
    assert _command(bl, "admin@example.com") is None


def test_a_full_list_read_just_before_a_change_does_not_undo_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "ARMY_SECRET", SECRET)
    pm = SimpleNamespace(reports=SimpleNamespace(list=lambda uid: []))

    def status(name):
        return army_status.blocks(pm, SimpleNamespace(name=name, uid=name))[0]

    before = time.time() - 600
    stale = [
        {"perfil": "freed", "estado": "codigo", "at": before},
        {"perfil": "flagged", "estado": None, "at": before},
        {"perfil": "other", "estado": "suspendido", "at": before},
    ]
    army_status.save(stale, full=True)
    # Changed in Army; their single pushes arrive first...
    army_status.save([{"perfil": "freed", "estado": None, "at": time.time()}], full=False)
    army_status.save([{"perfil": "flagged", "estado": "codigo", "at": time.time()}], full=False)
    # ...then the full list Army read a moment before those changes.
    assert army_status.save(stale, full=True) == []  # nothing to stop either
    assert (status("freed"), status("flagged"), status("other")) == (None, "codigo", "suspendido")
    # A list read after them replaces the copy as before.
    monkeypatch.setattr(army_status, "FRESH", 0)
    army_status.save([{"perfil": "other", "estado": None, "at": time.time()}], full=True)
    assert (status("freed"), status("flagged"), status("other")) == (None, None, None)
