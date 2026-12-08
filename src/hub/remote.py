"""The hub's stand-in for BrowserLauncher: browsers run on the operators' PCs.

A launch takes a lease (profile -> user) and queues a command for that user's
agent. The agent long-polls for commands, downloads the profile, runs it, and
uploads the data when the browser closes, which ends the lease.
"""

from __future__ import annotations

import contextlib
import os
import queue
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator
from typing import Any

from ..core import config
from ..core.config import DATA_DIR
from ..core.strings import get_string
from ..models.profile import Profile
from ..services.browser.launcher import BrowserControlError, ProfileBusyError, _LaunchResult
from ..services.profile.transfer import data_stamp, read_meta
from . import agent_code

# An agent polls every POLL_WAIT seconds at most; silent for longer = offline.
POLL_WAIT = 25
AGENT_TIMEOUT = POLL_WAIT + 15


def sync_mode(profile_dir: str) -> dict:
    """How the agent moves this profile (config.HUB_SYNC), sent with its commands:
    light, with `full` when its last full upload is HUB_FULL_DAYS old. Before light
    sync every upload was full, so the last one counts when there is no hub_full.
    A profile the hub refused whole (hub_too_big: over HUB_MAX_BUNDLE_MB) goes light
    even with HUB_SYNC=full, until a whole upload is due again (HUB_FULL_DAYS, at
    least a day): zipping gigabytes on each close only to be refused helps nobody."""
    meta = read_meta(profile_dir)
    days = config.HUB_FULL_DAYS
    refused = (meta.get("hub_too_big") or {}).get("ts") or 0
    if config.HUB_SYNC != "light" and time.time() - refused >= max(days, 1) * 86400:
        return {}
    last = max((meta.get("hub_full") or meta.get("hub_upload") or {}).get("ts") or 0, refused)
    return {"sync": "light", "full": bool(days) and time.time() - last >= days * 86400}


class AgentOfflineError(Exception):
    """The user's agent is not connected."""

    key = "err_agent_offline"


class AgentOutdatedError(AgentOfflineError):
    """The user's installed agent runs older code than the hub: it gets nothing to
    open until it updates (once its browsers are closed). An older agent may upload
    profiles without their cookies."""

    key = "err_agent_outdated"


class AgentInstallerError(AgentOutdatedError):
    """Outdated with other libraries: only the new installer brings it up to date."""

    key = "err_agent_installer"


class RemoteLauncher:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._leases: dict[str, str] = {}
        # Who held each profile last: only they may send its data back once the
        # lease is gone, or take it again from an agent's poll.
        # ponytail: in memory, a hub restart forgets it; persist in hub.json if that matters.
        self._last: dict[str, str] = {}
        self._queues: dict[str, queue.Queue] = defaultdict(queue.Queue)
        self._seen: dict[str, float] = {}
        self._results: dict[str, _LaunchResult] = {}
        self._busy: set[str] = set()
        # Requests waiting for an agent's answer: id -> (user, event, answer).
        self._pending: dict[str, tuple[str, threading.Event, dict]] = {}
        # Agent updates (hub/agent_code.py, hub/routes.poll): what each user's agent
        # reported on its last poll, and who was asked to update.
        self.agents: dict[str, dict] = {}
        self.update_now: set[str] = set()
        self.install_newer: dict[str, str] = {}  # user -> requested installer slot
        # When each user last authorized an agent: the panel says "connecting" for a while.
        self.authorized: dict[str, float] = {}
        # One-time codes the panel hands an agent for its key: code -> (user, expiry).
        self.agent_codes: dict[str, tuple[str, float]] = {}
        # The extensions a profile loads, sent with its launch (Container wires it).
        self.extensions: Callable[[Profile], list[dict]] = lambda profile: []
        # Group and accounts for the start page (label.details()) and what the
        # launching user may report, sent the same way.
        self.details: Callable[[Profile, str], dict] = lambda profile, user: {}
        # The closed networks army_status last delivered to each open profile.
        self.closed_networks: dict[str, dict[str, str]] = {}

    # --- hub side --------------------------------------------------------------

    def online(self, user: str) -> bool:
        return time.monotonic() - self._seen.get(user, float("-inf")) < AGENT_TIMEOUT

    def _lease(self, user: str, name: str) -> None:
        """Caller holds self._lock."""
        if name in self._leases or name in self._busy:
            raise ProfileBusyError(name)
        if not self.online(user):
            raise AgentOfflineError(user)
        info = self.agents.get(user, {})
        # Only installed agents (code and req) update, as in hub/routes.poll.
        if info.get("code") and info.get("req") and info["code"] != agent_code.hub_code()[0]:
            if info["req"] != agent_code.hub_requirements():
                raise AgentInstallerError(user)
            raise AgentOutdatedError(user)
        self._leases[name] = self._last[name] = user

    def dispatch(self, user: str, profile: Profile) -> None:
        """Lease the profile to `user` and ask their agent to launch it."""
        # What the agent's local copy must match to open without a download.
        data_dir = os.path.join(DATA_DIR, profile.name)
        stamp, mode = data_stamp(data_dir), sync_mode(data_dir)
        with self._lock:
            self._lease(user, profile.name)
            self._results[profile.name] = _LaunchResult()
            command = {"op": "launch", "profile": profile.to_dict(), "stamp": stamp, **mode}
            extras = {
                "extensions": self.extensions(profile),
                "details": self.details(profile, user),
            }
            self._queues[user].put({**command, **extras})

    def _call(self, user: str, command: dict, timeout: float) -> Any:
        """Send `command` to `user`'s agent and return its answer's result."""
        request_id = uuid.uuid4().hex
        done, answer = threading.Event(), {}
        with self._lock:
            self._pending[request_id] = (user, done, answer)
        self._queues[user].put({**command, "id": request_id})
        try:
            if not done.wait(timeout):
                raise BrowserControlError(get_string("err_pc_timeout"), status=504)
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
        if not answer.get("ok"):
            raise BrowserControlError(answer.get("error") or "Failed", answer.get("status", 400))
        return answer.get("result")

    def answer(self, user: str, request_id: str, answer: dict) -> bool:
        """An agent's reply to `_call`; False unless it was asked of that agent."""
        with self._lock:
            entry = self._pending.get(request_id)
        if entry is None or entry[0] != user:
            return False
        entry[2].update(answer)
        entry[1].set()
        return True

    def run_check(self, user: str, op: str, params: dict, timeout: float) -> Any:
        """Run a proxy check on `user`'s PC: its proxies are reachable from there
        (a Tailscale address, say), not necessarily from the hub."""
        if not self.online(user):
            raise AgentOfflineError(user)
        return self._call(user, {"op": op, "params": params}, timeout)

    def install_chrome(self, user: str, version: str) -> None:
        """Ask `user`'s agent to install a Chrome engine build; its polls report it."""
        if not self.online(user):
            raise AgentOfflineError(user)
        self._queues[user].put({"op": "chrome_install", "version": version})

    def cookies(self, user: str, profile: Profile, action: str, params: dict) -> Any:
        """Export/import a stopped profile's cookies on `user`'s PC (cookies.py runs there)."""
        with self._lock:
            self._lease(user, profile.name)
        try:
            command = {"op": "cookies", "profile": profile.to_dict(), "action": action}
            command |= {**sync_mode(os.path.join(DATA_DIR, profile.name)), "full": False}
            return self._call(user, {**command, "params": params}, timeout=300)
        finally:
            self.release(profile.name, user)

    def leases(self) -> dict[str, str]:
        with self._lock:
            return dict(self._leases)

    def holder(self, name: str) -> str | None:
        with self._lock:
            return self._leases.get(name)

    def last_holder(self, name: str) -> str | None:
        with self._lock:
            return self._last.get(name)

    def release(self, name: str, user: str) -> bool:
        """End `user`'s lease. False if someone else holds the profile."""
        with self._lock:
            if self._leases.get(name, user) != user:
                return False
            self._leases.pop(name, None)
            result = self._results.get(name)
        if result:
            result.settle(False, "Browser closed")
        return True

    # --- agent side ------------------------------------------------------------

    def touch(self, user: str, running: set[str]) -> None:
        """Mark the agent alive; re-lease what it runs (the hub may have restarted)."""
        with self._lock:
            self._seen[user] = time.monotonic()
            for name in running:
                if name not in self._leases and self._last.get(name, user) == user:
                    self._leases[name] = self._last[name] = user

    def next_command(self, user: str) -> dict | None:
        with contextlib.suppress(queue.Empty):
            return self._queues[user].get_nowait()
        return None

    def report(self, user: str, name: str, ok: bool, error: str | None) -> None:
        with self._lock:
            if self._leases.get(name) != user:
                return
            result = self._results.get(name)
            if not ok:
                self._leases.pop(name, None)
        if result:
            result.settle(ok, error)

    # --- IBrowserLauncher, as the existing API routes use it -------------------

    def is_running(self, profile_name: str) -> bool:
        with self._lock:
            return profile_name in self._leases

    def running_profile_names(self) -> set[str]:
        with self._lock:
            return set(self._leases)

    def running_count(self) -> int:
        return len(self.running_profile_names())

    def stop_profile(self, profile_name: str, timeout: int = 2) -> bool:
        """Ask the holder's agent to stop; the lease ends once it uploads.

        With the agent offline the lease is dropped at once: its PC is gone and
        nothing newer than the last upload can arrive (a late upload is still
        accepted while nobody else holds the profile).
        """
        user = self.holder(profile_name)
        if user is None:
            return False
        if self.online(user):
            self._queues[user].put({"op": "stop", "name": profile_name})
        else:
            self.release(profile_name, user)
        return True

    @contextlib.contextmanager
    def exclusive(self, profile_name: str) -> Iterator[None]:
        with self._lock:
            if profile_name in self._leases or profile_name in self._busy:
                raise ProfileBusyError(profile_name)
            self._busy.add(profile_name)
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(profile_name)

    def wait_for_launch(self, profile_name: str, timeout: float) -> tuple[bool, str | None]:
        with self._lock:
            result = self._results.get(profile_name)
        if result is None:
            return False, "No launch in progress"
        if not result.settled.wait(timeout):
            return False, "timeout"
        return result.ok, result.error

    def control(
        self,
        profile_name: str,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60,
    ) -> Any:
        """Run a page action in the browser on the PC that holds the profile."""
        user = self.holder(profile_name)
        if user is None:
            raise BrowserControlError(get_string("err_browser_not_running"), status=409)
        if not self.online(user):
            raise BrowserControlError(get_string("err_user_pc_offline", user=user), status=503)
        command = {"op": "control", "name": profile_name, "action": action}
        return self._call(user, {**command, "params": params or {}}, timeout + 5)

    def shutdown_all(self) -> None:
        pass
