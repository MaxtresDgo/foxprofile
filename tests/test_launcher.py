import threading

import pytest

from src.models.profile import Profile
from src.services.browser import launcher as launcher_mod
from src.services.browser.launcher import BrowserLauncher, ProfileBusyError
from src.ui.actions.browser import launch_or_stop
from src.ui.state import AppState


class FakeProc:
    def poll(self):
        return None


@pytest.fixture
def bl(monkeypatch):
    spawned = []

    def spawn(profile, extensions=(), details=None):
        spawned.append(profile.name)
        return FakeProc()

    monkeypatch.setattr(launcher_mod, "spawn_browser", spawn)
    monkeypatch.setattr(launcher_mod, "wait_for_exit", lambda *a: None)
    b = BrowserLauncher()
    monkeypatch.setattr(b, "_monitor_process", lambda *a: None)
    b.spawned = spawned
    yield b
    # Fake processes must not reach terminate() at interpreter exit.
    b._active_sessions.clear()


def test_second_launch_returns_false_without_callbacks(bl):
    calls = []
    assert bl.start_thread(Profile(name="p"), lambda m: None) is True
    started = bl.start_thread(
        Profile(name="p"),
        lambda m: None,
        on_start=lambda: calls.append("start"),
        on_stop=lambda: calls.append("stop"),
    )
    assert started is False
    assert calls == []
    assert bl.spawned == ["p"]


def test_concurrent_launches_spawn_one_browser(bl, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_spawn(profile, extensions=(), details=None):
        entered.set()
        release.wait(5)
        bl.spawned.append(profile.name)
        return FakeProc()

    monkeypatch.setattr(launcher_mod, "spawn_browser", slow_spawn)
    first = threading.Thread(target=bl.start_thread, args=(Profile(name="p"), lambda m: None))
    first.start()
    assert entered.wait(5)
    try:
        with pytest.raises(ProfileBusyError):
            bl.start_thread(Profile(name="p"), lambda m: None)
    finally:
        release.set()
        first.join(5)
    assert bl.spawned == ["p"]
    assert bl.is_running("p")


def test_failed_spawn_releases_the_profile(bl, monkeypatch):
    def broken(profile, extensions=(), details=None):
        raise OSError("no runner")

    monkeypatch.setattr(launcher_mod, "spawn_browser", broken)
    stopped = []
    assert bl.start_thread(Profile(name="p"), lambda m: None, on_stop=lambda: stopped.append(1))
    assert stopped == [1]
    with bl.exclusive("p"):
        pass


def test_reports_use_a_per_launch_bridge_and_revoke_it_on_close(bl, monkeypatch):
    from tests.test_reporting_bridge import send

    stopped = []
    monkeypatch.setattr(
        launcher_mod, "wait_for_exit", lambda proc, name, notify: stopped.append(notify)
    )
    bl.report = lambda profile, body: {"id": body.request_id}
    assert bl.start_thread(Profile(name="p"), lambda message: None)
    bridge = bl._report_bridges["p"]
    body = {"request_id": "a" * 32, "platform": "facebook", "status": "suspendido"}
    assert send(bridge, body)[0] == 200
    # wait_for_exit runs on its own thread.
    import time

    deadline = time.monotonic() + 3
    while not stopped and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stopped
    stopped[0]()
    assert "p" not in bl._report_bridges and not bridge.thread.is_alive()


class _Profiles:
    def __init__(self, *names):
        self.profiles = {n: Profile(name=n) for n in names}


def test_ui_click_does_not_stay_loading_when_launched_elsewhere(bl, monkeypatch):
    state = AppState()
    # The API launched the profile between the UI's is_running check and its
    # start_thread call.
    monkeypatch.setattr(bl, "is_running", lambda name: False)
    bl.start_thread(Profile(name="p"), lambda m: None)

    launch_or_stop("p", _Profiles("p"), bl, state, lambda m: None)

    assert not state.is_loading("p")
    assert "p" not in state.failed
    assert bl.spawned == ["p"]


def test_a_raising_callback_does_not_leave_the_profile_busy(bl):
    def boom():
        raise RuntimeError("UI gone")

    with pytest.raises(RuntimeError):
        bl.start_thread(Profile(name="p"), lambda m: None, on_start=boom)
    with bl.exclusive("p"):
        pass
    assert bl.spawned == []


def test_an_old_session_ending_keeps_the_newer_launch(bl, monkeypatch):
    exits = []
    monkeypatch.setattr(
        launcher_mod, "wait_for_exit", lambda proc, name, notify: exits.append(notify)
    )
    bl.start_thread(Profile(name="p"), lambda m: None)
    # The first browser is gone but its exit callback has not run yet.
    bl._active_sessions.clear()
    bl._stop_notifiers.clear()
    bl.start_thread(Profile(name="p"), lambda m: None)

    exits[0]()

    assert bl.is_running("p")
    assert bl.spawned == ["p", "p"]


def test_api_launch_answers_409_when_the_browser_appeared_meanwhile(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    monkeypatch.chdir(tmp_path)
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    assert client.post("/api/v1/profiles", json={"name": "p"}).status_code in (200, 201)
    monkeypatch.setattr(container.browser_launcher, "is_running", lambda name: False)
    monkeypatch.setattr(container.browser_launcher, "start_thread", lambda *a, **k: False)

    r = client.post("/api/v1/browser/p/launch")

    assert r.status_code == 409
    assert r.json()["detail"] == "Browser already running"


def test_api_launch_says_to_check_the_proxy_when_it_has_no_internet(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.app import create_app
    from src.core.container import Container

    monkeypatch.chdir(tmp_path)
    container = Container()
    client = TestClient(create_app(container), base_url="http://127.0.0.1")
    assert client.post("/api/v1/profiles", json={"name": "p"}).status_code in (200, 201)
    bl = container.browser_launcher
    monkeypatch.setattr(bl, "start_thread", lambda *a, **k: True)
    error = "ProxyUnreachable: no internet connection through proxy 203.0.113.5:8080 (timed out)"
    monkeypatch.setattr(bl, "wait_for_launch", lambda name, timeout: (False, error))

    r = client.post("/api/v1/browser/p/launch", headers={"Accept-Language": "es"})

    assert r.status_code == 502
    assert r.json() == {
        "success": False,
        "message": "Sin internet a través del proxy 203.0.113.5:8080. "
        "Revisa el proxy o la conexión de esta PC.",
    }


def test_control_answers_when_the_browser_drops_the_connection(bl):
    """A browser closing mid-request (e.g. during a sync long-poll) is a 504, not a crash."""
    import socket

    from src.services.browser.launcher import BrowserControlError

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def accept_and_hang_up():
        conn, _ = server.accept()
        conn.recv(65536)
        conn.close()

    threading.Thread(target=accept_and_hang_up, daemon=True).start()
    bl._active_sessions["p"] = FakeProc()
    bl._controls["p"] = (server.getsockname()[1], "token")
    with pytest.raises(BrowserControlError) as caught:
        bl.control("p", "record_poll", {"timeout": 20}, timeout=5)
    assert caught.value.status == 504
    server.close()
