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

    assert _push(client, [{"perfil": "shop", "estado": None, "at": time.time()}]).status_code == 204
    assert client.post(launch, headers=ana).status_code == 202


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
