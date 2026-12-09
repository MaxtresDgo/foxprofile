"""FoxProfile agent: runs the hub's profiles on this PC.

    python -m src.agent [--hub http://192.0.2.10:8000] [--home] [--console]

Signs in through the browser: the hub's panel asks the operator to authorize this
agent and hands it a key, kept in agent.json next to .env. The agent connects out
to the hub, so the PC needs no open ports. A profile's data is downloaded when it
launches and uploaded back, then deleted here, when its browser closes.

On Windows and macOS it lives in the tray (menu bar), with no console window; its
menu opens the panel, switches account or shows the log in a window. --console
(or a system without a tray) keeps it in the terminal instead. --home runs it from
the per-user data folder (%LOCALAPPDATA%\\FoxProfile, ~/Library/Application
Support/FoxProfile), as the Windows and macOS installers do.

Installed agents follow the hub's version: when the hub runs other code, the
agent downloads it once no browser is open and restarts (src/hub/agent_code.py).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "--home" in sys.argv:
    # Before src.core.config: it reads .env and resolves data paths from the cwd.
    _base = (
        os.path.expanduser("~/Library/Application Support")
        if sys.platform == "darwin"
        else os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    )
    _home = os.path.join(_base, "FoxProfile")
    os.makedirs(_home, exist_ok=True)
    os.chdir(_home)
    if os.name == "nt":
        # The profiles live outside AppData, as AdsPower's: C:\Users\<user>\FoxProfiles,
        # a short path for Chrome's deep folders, easy to find, and private to its
        # Windows user like the rest of their folder (it holds sessions).
        # FOXPROFILE_PROFILES_ROOT (in .env) moves it, say to another disk: one per
        # Windows user. A folder it cannot make keeps them in the agent's, as before.
        try:
            from dotenv import load_dotenv  # noqa: E402

            load_dotenv(os.path.join(_home, ".env"))
        except ImportError:
            pass
        _root = os.getenv("FOXPROFILE_PROFILES_ROOT") or os.path.expanduser("~\\FoxProfiles")
        try:
            os.makedirs(os.path.join(_root, "perfiles"), exist_ok=True)
            os.environ.setdefault("FOXPROFILE_DATA_DIR", os.path.join(_root, "perfiles"))
        except OSError:
            pass

import argparse  # noqa: E402
import collections  # noqa: E402
import contextlib  # noqa: E402
import dataclasses  # noqa: E402
import getpass  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import ipaddress  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import pathlib  # noqa: E402
import re  # noqa: E402
import secrets  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402
import webbrowser  # noqa: E402
import zipfile  # noqa: E402
from collections.abc import Callable  # noqa: E402

from chrome_engine.fetch import installed_versions as fetch_installed_versions  # noqa: E402
from src.api.schemas.proxy import GeoCheckResponse  # noqa: E402
from src.core.config import (  # noqa: E402
    DATA_DIR,
    EXTENSIONS_DIR,
    HUB_URL,
    LAUNCH_WAIT_TIMEOUT,
    LOG_DIR,
)
from src.core.container import Container  # noqa: E402
from src.core.logging import get_logger, setup_logging  # noqa: E402
from src.core.strings import current_language, get_string, set_language  # noqa: E402
from src.hub import agent_code, installers  # noqa: E402
from src.hub.agent_auth import SignIn, pc_name  # noqa: E402
from src.models.profile import Profile  # noqa: E402
from src.services.browser import chrome_prefetch, cookies  # noqa: E402
from src.services.browser import extensions as ext_files  # noqa: E402
from src.services.browser.launcher import BrowserControlError, proxy_down_message  # noqa: E402
from src.services.profile import adspower  # noqa: E402
from src.services.profile.transfer import (  # noqa: E402
    _CACHE_DIRS,
    CHECKPOINTS,
    COOKIES_GZ,
    COOKIES_SHA,
    IntegrityError,
    export_to_zip,
    file_sha256,
    import_from_zip,
    last_verified,
    pack_cookies,
    read_cookies,
    read_meta,
    save_checkpoint,
    swap_in,
    update_meta,
)
from src.services.proxy.geo_check import check_geo  # noqa: E402

logger = get_logger("agent")
RETRY_SECONDS = 10
# Profiles go up in pieces: Cloudflare caps a request at 100 MB and 100 s.
PART_BYTES = 8 * 1024 * 1024
# What a hub without a route answers: older than the pieces above.
OLD_HUB = (404, 405)
CREDENTIALS = pathlib.Path("agent.json")
# Seconds between cookie checkpoints of each open profile; 0 turns them off. A
# crash, or an export that fails after the close, uploads the last verified one
# instead of what the browser left behind. Written only when the cookies changed.
CHECKPOINT_SECONDS = 20
# Each profile's data stays on this PC after its upload (Agent.cache_root), so
# it still opens when the hub or the internet is down; a copy unused for
# CACHE_DAYS goes, and the least used ones while all of them take more than
# CACHE_MAX_GB or the disk has under CACHE_MIN_FREE_GB free. It opens without a
# download only while the hub's copy is exactly the one uploaded from it (same
# data_stamp), and offline from the tray. With light sync it is the profile's
# data on this PC: the light bundle from the hub goes over it.
CACHE_DAYS = 30
CACHE_MAX_GB = 20
CACHE_MIN_FREE_GB = 2
# Seconds a restarted agent waits for the one before it to let go of agent.lock,
# and that Quit gives the tray before the process ends anyway (App.quit).
RESTART_WAIT = 30
QUIT_GRACE = 10
ICON = pathlib.Path(__file__).parent / "assets" / "icon.png"


def say(msg: str) -> None:
    logger.info(msg)
    if sys.stdout:  # None under pythonw (no console)
        print(time.strftime("%H:%M:%S"), msg, flush=True)


def trace(name: str, step: str, warn: bool = False, **data) -> None:
    """One line per step of a profile's download or upload, in the agent's log
    file: what to read when a profile comes back without its sessions."""
    line = json.dumps(data, ensure_ascii=False, default=str)
    (logger.warning if warn else logger.info)("[sync %s] %s %s", name, step, line)


# The browsers' own cookie stores: Camoufox (Firefox) and Chrome (old and new place).
_COOKIE_STORES = ("cookies.sqlite", "Default/Cookies", "Default/Network/Cookies")


def store_info(local: pathlib.Path) -> dict:
    """Size and age of a profile dir's cookie stores, and the whole dir's size."""
    files, size = 0, 0
    for f in local.rglob("*") if local.is_dir() else ():
        if f.is_file():
            files += 1
            size += f.stat().st_size
    stores = {}
    for rel in (*_COOKIE_STORES, COOKIES_GZ):
        f = local / rel
        if f.is_file():
            st = f.stat()
            stores[rel] = {"bytes": st.st_size, "modified": time.ctime(st.st_mtime)}
    return {"files": files, "bytes": size, "stores": stores}


def account_dir(user: str) -> str:
    """A hub account as a folder name: an email stays readable."""
    return re.sub(r"[^\w.@+-]", "_", user).strip(". ") or "_"


# Where agents 3.0.123 to 3.0.125 kept them on Windows: C:\FoxProfiles\<user>.
LEGACY_ROOT = pathlib.Path("C:/FoxProfiles")


def move_old_layout(data_root: pathlib.Path, cache_base: pathlib.Path) -> None:
    """Move what an earlier agent left, in its own folder (the cwd: camoufox_data,
    profile-cache/<name> and its record) or in LEGACY_ROOT/<user> (perfiles,
    cache/<account>): the profiles still to upload into data_root, the copies into
    cache_base/<account>."""
    legacy = LEGACY_ROOT / getpass.getuser()
    olds = [(pathlib.Path("camoufox_data"), pathlib.Path("profile-cache"))]
    olds.append((legacy / "perfiles", legacy / "cache"))
    for old_data, old_cache in olds:
        if old_data.is_dir() and old_data.resolve() != data_root.resolve():
            for d in old_data.iterdir():
                if d.is_dir() and not (data_root / d.name).exists():
                    try:
                        shutil.move(str(d), str(data_root / d.name))
                    except OSError as e:
                        logger.warning("Could not move %s to %s: %s", d, data_root, e)
        same = old_cache.resolve() == cache_base.resolve()
        records = sorted(old_cache.glob("*.json")) if old_cache.is_dir() else []
        if not same:  # copies already filed by account
            records += sorted(old_cache.glob("*/*.json"))
        for record in records:
            try:
                user = json.loads(record.read_text(encoding="utf-8")).get("user") or ""
            except (OSError, ValueError):
                continue
            dest, copy = cache_base / account_dir(user), record.with_suffix("")
            if not copy.is_dir() or (dest / record.name).exists():
                continue
            try:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(copy), str(dest / copy.name))
                shutil.move(str(record), str(dest / record.name))
            except OSError as e:
                logger.warning("Could not move the copy of %s: %s", copy.name, e)
        # rmdir only takes empty folders; never the ones in use.
        empty = [old_data] if old_data.resolve() != data_root.resolve() else []
        if not same and old_cache.is_dir():
            empty += [d for d in old_cache.iterdir() if d.is_dir()] + [old_cache]
        for d in empty:
            with contextlib.suppress(OSError):
                d.rmdir()
    for d in (legacy, LEGACY_ROOT):
        with contextlib.suppress(OSError):
            d.rmdir()


def drop_cookie_store(local: pathlib.Path) -> int:
    """Delete the browser's own cookie store and its journal (the pack refills it):
    after another PC's sessions, none of this copy's comes back. How many files."""
    gone = 0
    for rel in _COOKIE_STORES:
        for suffix in ("", "-journal", "-wal", "-shm"):
            f = local / (rel + suffix)
            if f.is_file():
                f.unlink()
                gone += 1
    return gone


def merge_cookies(text: str, previous: str | None) -> tuple[str, int]:
    """`text` plus the cookies of `previous` it lacks (same domain, name and path):
    after a failed restore the browser never had them, so they are not dropped."""
    current = json.loads(text)
    have = {(c.get("domain"), c.get("name"), c.get("path")) for c in current}
    extra = [
        c
        for c in json.loads(previous or "[]")
        if (c.get("domain"), c.get("name"), c.get("path")) not in have
    ]
    return json.dumps(current + extra, ensure_ascii=False), len(extra)


def cookie_domains(text: str | None, top: int = 8) -> dict:
    """The sites with most cookies in extension JSON: which sessions travel."""
    try:
        items = json.loads(text or "[]")
    except ValueError:
        return {}
    counts = collections.Counter(str(c.get("domain", "")).lstrip(".") for c in items)
    return dict(counts.most_common(top))


def _request(url: str, key: str = "", timeout: float = 10, body: dict | None = None):
    # Cloudflare's Browser Integrity Check answers 403 (error 1010) to Python-urllib.
    headers = {"User-Agent": "FoxProfile-Agent"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as r:
        return json.loads(r.read())


def check_hub(url: str) -> str | None:
    """None when `url` is a FoxProfile hub, otherwise why not."""
    try:
        info = _request(url + "/api/v1/info")
    except (OSError, ValueError) as e:
        return get_string("agent_cannot_reach", url=url, error=e)
    if info.get("mode") != "hub":
        return get_string("agent_not_hub", url=url)
    return None


def who_is(hub: str, key: str) -> dict:
    return _request(hub + "/api/v1/hub/me", key)


def redeem(hub: str, code: str) -> str:
    """The agent key behind the panel's one-time code."""
    return _request(hub + "/api/v1/hub/agent-code", body={"code": code})["key"]


class HubClient:
    def __init__(self, url: str, user: str, key: str, display: str = "") -> None:
        self.url, self.user, self.key, self.display = url, user, key, display
        # Called on a 401: the key was revoked (or replaced by another sign-in).
        self.on_unauthorized = lambda: None
        # Whether the last answer came from the hub; None before the first one.
        self.reachable: bool | None = None

    @property
    def label(self) -> str:
        """First name from the identity platform for the tray and console; else the account."""
        return next(iter((self.display or self.user).split()), "")

    def call(self, method: str, path: str, data=None, timeout: float = 60, raw=False, headers=None):
        try:
            result = self._send(method, path, data, timeout=timeout, raw=raw, headers=headers)
        except urllib.error.HTTPError as e:
            # A 5xx is Cloudflare's (502, 530) when the hub behind it is down.
            self.reachable = e.code < 500
            if e.code == 401:
                self.on_unauthorized()
            raise
        except OSError:
            self.reachable = False
            raise
        self.reachable = True
        return result

    def _send(self, method, path, data=None, timeout: float = 60, raw=False, headers=None):
        headers = {
            "User-Agent": "FoxProfile-Agent",
            "Authorization": f"Bearer {self.key}",
            **(headers or {}),
        }
        if isinstance(data, bytes):
            headers.setdefault("Content-Type", "application/json")
        if hasattr(data, "seek"):
            headers["Content-Type"] = "application/zip"
            headers["Content-Length"] = str(os.fstat(data.fileno()).st_size)
        req = urllib.request.Request(
            self.url + "/api/v1" + path, data=data, headers=headers, method=method
        )
        resp = urllib.request.urlopen(req, timeout=timeout)
        if raw:
            return resp
        with resp:
            body = resp.read()
        return json.loads(body) if body else None


class Agent:
    def __init__(self, hub: HubClient, status=lambda key, **kw: None, notify=say) -> None:
        self.hub = hub
        self.status = status
        self.notify = notify
        # Reported on every poll, for the hub to decide on updates (hub.routes.poll).
        self.identity = {
            "code": agent_code.code_id(),
            "req": agent_code.installed_requirements() or "",
            "pc": pc_name(),
            "ver": agent_code.installed_version(),
            "chrome_os": chrome_prefetch.host() or "",
        }
        self.restart = False  # set when an update is unpacked: run() returns
        # Installed agents follow their hub's code; a dev hub deploys the dev branch.
        self.follow_updates = True
        # Which installers this agent runs on its own: dev agents take the hub's dev
        # builds (<system>-dev), so they never turn into a production agent.
        self.dev = False
        self._skipped_update = ""
        # What the panel shows about this PC (hub POST /agent/status): the browser
        # download, an update, or the profiles being opened or saved right now.
        self.browser_download: int | None = None  # percent, -1 before it is known
        # Chrome engine builds the panel asked for (op chrome_install): version -> percent.
        self.chrome_installs: dict[str, int] = {}
        self.chrome_error = ""  # "<version> <error>" of the last failed one, for the panel
        self.updating = False
        # The new installer (install_update): its download, opened, or why it failed.
        self.installer: dict | None = None
        self._ops: dict[str, str] = {}  # profile -> "opening" | "syncing"
        # Profiles downloaded by this run: their os_type and engine open the
        # browser that packs the cookies when they are uploaded.
        self._profiles: dict[str, Profile] = {}
        # SHA-256 of each open profile's last checkpoint: unchanged cookies are not saved again.
        self._checkpointed: dict[str, str] = {}
        # Unpacked extension folders of each launch (what the hub sent with it).
        self._ext_dirs: dict[str, list[str]] = {}
        self._sent: tuple = ()
        self._activity_lock = threading.Lock()
        threading.Thread(target=self._heartbeat, daemon=True).start()
        if CHECKPOINT_SECONDS:
            threading.Thread(target=self._checkpoints, daemon=True).start()
        container = Container(hub=False)
        self.bl = container.browser_launcher
        self.bl.extensions = lambda profile: self._ext_dirs.get(profile.name, [])
        # Group and accounts for each launch's start page, as the hub sent them.
        self._details: dict[str, dict] = {}
        self.bl.details = lambda profile: self._details.get(profile.name, {})
        self.bl.report = self._account_report
        self.proxies = container.proxy_service
        self.data_root = pathlib.Path(DATA_DIR)
        self.data_root.mkdir(parents=True, exist_ok=True)
        # The copies, one folder per hub account (cache_root): next to the profiles
        # when they live outside the agent's folder (C:\\FoxProfiles\\<user>\\cache).
        self.cache_base = (
            self.data_root.parent / "cache"
            if self.data_root.is_absolute()
            else pathlib.Path("profile-cache")
        )
        self._cache_root: pathlib.Path | None = None
        self.cache_base.mkdir(parents=True, exist_ok=True)  # next to perfiles from the start
        move_old_layout(self.data_root, self.cache_base)

    @property
    def cache_root(self) -> pathlib.Path:
        """The signed-in account's copies: switching accounts keeps each one's."""
        return self._cache_root or self.cache_base / account_dir(self.hub.user)

    @cache_root.setter
    def cache_root(self, path: pathlib.Path) -> None:
        self._cache_root = path

    @property
    def online(self) -> bool:
        """Not known to be down: profiles open from the hub, not from local copies."""
        return self.hub.reachable is not False

    def q(self, name: str) -> str:
        return urllib.parse.quote(name, safe="")

    def _account_report(self, profile: Profile, body) -> dict:
        return self.hub.call(
            "POST",
            f"/profiles/{self.q(profile.name)}/account-reports",
            body.model_dump_json().encode(),
            timeout=15,
        )

    # --- activity (the panel's "Your PC" line) ---------------------------------

    def activity(self) -> dict:
        if self.updating:
            return {"state": "updating"}
        inst = self.installer
        # Opened: until the installer restarts this agent; a cancelled one stops showing.
        if inst and not (
            inst["state"] == "installer_opened" and time.monotonic() - inst["at"] > 600
        ):
            return {k: v for k, v in inst.items() if k != "at"}
        if self.browser_download is not None:
            pct = self.browser_download if self.browser_download >= 0 else None
            return {"state": "downloading", "pct": pct}
        if self.chrome_installs:
            version, pct = next(iter(self.chrome_installs.items()))
            return {"state": "downloading", "build": version, "pct": pct if pct >= 0 else None}
        ops = list(self._ops.items())
        if ops:
            # Every profile being saved, for its row in the panel.
            syncing = sorted(n for n, s in ops if s == "syncing")
            return {"state": ops[0][1], "profile": ops[0][0], "syncing": syncing}
        return {"state": "ready"}

    def report(self, force: bool = False) -> None:
        """Tell the hub what this PC is doing, when it changed (or `force`)."""
        if not self.hub.key:
            return
        now = self.activity()
        with self._activity_lock:
            if not force and tuple(now.items()) == self._sent:
                return
            self._sent = tuple(now.items())
        threading.Thread(target=self._send_activity, args=(now,), daemon=True).start()

    def _send_activity(self, activity: dict) -> None:
        with contextlib.suppress(OSError, urllib.error.URLError, ValueError):
            self.hub.call("POST", "/hub/agent/status", json.dumps(activity).encode(), timeout=10)

    def _heartbeat(self) -> None:
        # The hub forgets a busy state it has not heard about for a while (a long
        # upload has no percentage to report): repeat it while busy.
        while True:
            time.sleep(10)
            if self.activity()["state"] != "ready":
                self.report(force=True)

    def _checkpoints(self) -> None:
        # By the wall clock, checked every 5 s: a long sleep() stops counting while
        # the PC is suspended, and a laptop's lid would push checkpoints back.
        last: dict[str, float] = {}
        while True:
            time.sleep(5)
            running = self.bl.running_profile_names()
            last = {n: t for n, t in last.items() if n in running}
            for name in running:
                due = time.time() - last.setdefault(name, time.time()) >= CHECKPOINT_SECONDS
                if due and name not in self._ops:  # not while it is opening or saving
                    self.checkpoint(name)
                    last[name] = time.time()

    def checkpoint(self, name: str) -> None:
        """Keep the open profile's cookies on this PC, checked back from disk; not
        again while they are the same as the last time."""
        try:
            text = cookies.as_json(self.bl.control(name, "cookies", timeout=30))
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if self._checkpointed.get(name) == digest:
                return
            entry = save_checkpoint(str(self.data_root / name), text)
        except (BrowserControlError, OSError, ValueError) as e:
            trace(name, "checkpoint.failed", warn=True, error=e)
            return
        self._checkpointed[name] = digest
        trace(
            name,
            "checkpoint.saved",
            warn=not entry["verified"],
            cookies=entry["cookies"],
            verified=entry["verified"],
            reason=entry["reason"],
        )

    @contextlib.contextmanager
    def busy(self, state: str, name: str):
        self._ops[name] = state
        self.report()
        try:
            yield
        finally:
            self._ops.pop(name, None)
            self.report()

    # --- commands --------------------------------------------------------------

    def launch(
        self,
        profile_dict: dict,
        extensions: list[dict] = (),
        details: dict | None = None,
        stamp: str | None = None,
        offline: bool = False,
        light: bool = False,
        full: bool = False,
    ) -> None:
        name = profile_dict["name"]
        self._details[name] = details or {}
        self._checkpointed.pop(name, None)
        try:
            with self.busy("opening", name):
                profile = self._download(name, profile_dict, stamp, offline, light, full)
                self._ext_dirs[name] = self._extensions(extensions)
        except Exception as e:
            say(get_string("agent_download_failed", name=name, error=e))
            self._status(name, False, f"Download failed on {self.hub.user}'s PC: {e}")
            return
        say(get_string("agent_launching", name=name))
        try:
            started = self.bl.start_thread(
                profile, lambda msg: logger.info(msg), on_stop=lambda: self._closed(name)
            )
        except Exception as e:
            self._status(name, False, str(e))
            return
        if not started:
            self._status(name, True, None)  # already running here
            return
        ok, error = self.bl.wait_for_launch(name, LAUNCH_WAIT_TIMEOUT)
        if error != "timeout":
            self._status(name, ok, error)
        say(
            get_string("agent_running", name=name)
            if ok
            else get_string("agent_failed", name=name, error=proxy_down_message(error) or error)
        )

    def install_chrome(self, version: str) -> None:
        """Install a Chrome engine build; the next polls report it as installed."""
        from chrome_engine import fetch

        if version in self.chrome_installs:
            return
        self.chrome_installs[version] = -1
        self.chrome_error = ""
        self.report()
        say(get_string("agent_chrome_installing", version=version))

        def progress(done: int, total: int) -> None:
            pct = done * 100 // total if total else -1
            if pct != self.chrome_installs.get(version):
                self.chrome_installs[version] = pct
                self.report()

        try:
            fetch.install(version, progress=progress)
            say(get_string("agent_chrome_installed", version=version))
        except Exception as e:
            say(get_string("agent_chrome_install_failed", version=version, error=e))
            self.chrome_error = f"{version} {e}"
        finally:
            self.chrome_installs.pop(version, None)
            self.report(force=True)

    def stop(self, name: str, said: str = "agent_stopped_panel") -> None:
        # stop_profile does not fire on_stop, so sync here.
        # Time for the browser to close and write its cookies before the upload.
        trace(name, "stop.requested")
        if name in self.bl.running_profile_names():
            # The live browser's cookies: exporting them once it closed can still fail.
            self.checkpoint(name)
        if self.bl.stop_profile(name, timeout=15):
            say(get_string(said, name=name))
            self._sync(name)
        else:
            # Not running here (lost launch, or already closed): just free it.
            self._call_quietly("POST", f"/hub/release/{self.q(name)}")

    def stop_all(self) -> None:
        """Close every browser and upload its data, e.g. before switching account."""
        for name in self.bl.running_profile_names():
            self.stop(name)

    def control(self, cmd: dict) -> None:
        """A page action from the hub (remote viewer, MCP) for a browser running here."""
        try:
            result = self.bl.control(cmd["name"], cmd["action"], cmd["params"])
        except BrowserControlError as e:
            self._answer(cmd["id"], ok=False, error=str(e), status=e.status)
            return
        self._answer(cmd["id"], ok=True, result=result)

    def cookie_job(self, cmd: dict) -> None:
        """Export or import a stopped profile's cookies; the hub holds its lease meanwhile."""
        name, params = cmd["profile"]["name"], cmd["params"]
        local = self.data_root / name
        try:
            profile = self._download(name, light=cmd.get("sync") == "light")
            if cmd["action"] == "export":
                text, count = cookies.export_cookies(
                    name, profile.os_type, params["format"], profile.engine, profile.chrome_version
                )
                result = {"text": text, "count": count}
            else:
                count = cookies.import_cookies(
                    name, profile.os_type, params["content"], profile.engine, profile.chrome_version
                )
                self._pack_cookies(name, local)
                self._upload(name, local)
                result = {"imported": count}
            say(get_string("agent_cookies", name=name, action=cmd["action"], count=count))
            self._answer(cmd["id"], ok=True, result=result)
        except cookies.CookieError as e:
            self._answer(cmd["id"], ok=False, error=str(e), status=400)
        except Exception as e:
            say(get_string("agent_cookies_failed", name=name, action=cmd["action"], error=e))
            self._answer(cmd["id"], ok=False, error=f"On {self.hub.user}'s PC: {e}", status=502)
        finally:
            shutil.rmtree(local, ignore_errors=True)

    def check(self, cmd: dict) -> None:
        """Check IP / Check proxy from the panel, run here: the browsers use the
        proxy from this PC, which may reach it when the hub cannot (Tailscale)."""
        params = cmd["params"]
        try:
            if cmd["op"].startswith("adspower_"):
                result = self._adspower(cmd["op"], params)
            elif cmd["op"] == "proxy_check":
                ok, message = self.proxies.check_proxy_sync(params["proxy"], params["timeout"])
                result = {"ok": ok, "message": message}
            else:
                geo = check_geo(params["proxy"], params["timezone"], params["locale"])
                result = GeoCheckResponse.from_result(geo).model_dump()
        except adspower.AdsPowerError as e:
            self._answer(cmd["id"], ok=False, error=str(e), status=400)
            return
        except Exception as e:
            self._answer(cmd["id"], ok=False, error=f"On {self.hub.user}'s PC: {e}", status=502)
            return
        self._answer(cmd["id"], ok=True, result=result)

    def _adspower(self, op: str, params: dict):
        """Read AdsPower on this PC for the panel's "Import from AdsPower"."""
        client = adspower.AdsPower(int(params["port"]), params.get("api_key") or "")
        if op == "adspower_list":
            return client.profiles()
        data = client.fetch(params["profile_id"])
        say(get_string("agent_adspower", name=data["name"]))
        return data

    def _answer(self, request_id: str, **answer) -> None:
        self._call_quietly("POST", f"/hub/result/{request_id}", json.dumps(answer).encode())

    def _closed(self, name: str) -> None:
        clean = self.bl.closed_cleanly(name)
        trace(name, "browser.closed_by_user" if clean else "browser.crashed", warn=not clean)
        say(get_string("agent_closed", name=name))
        threading.Thread(target=self._sync, args=(name, not clean), daemon=True).start()

    # --- data transfer ---------------------------------------------------------

    def _download(
        self,
        name: str,
        profile_dict: dict | None = None,
        stamp: str | None = None,
        offline: bool = False,
        light: bool = False,
        full: bool = False,
    ) -> Profile:
        """The profile's data into data_root: from the hub, or this PC's copy of it
        (profile_dict given: a launch) when the hub's is unchanged, unreachable or
        `offline` (opened from the tray while the hub is down). `light` (the hub's
        FOXPROFILE_HUB_SYNC): only the light bundle comes, over this PC's copy or
        alone; `full`: this close uploads the whole profile, the hub's backup."""
        local = self.data_root / name
        started = time.monotonic()
        trace(name, "download.start", pc=self.identity["pc"], user=self.hub.user, light=light)
        cached = self._cache_get(name) if profile_dict is not None else None
        was = (cached or {}).get("profile", {}).get("chrome_version")
        if cached and was != profile_dict.get("chrome_version"):
            # Another Chrome build (a downgrade on the hub): Chromium cannot read a
            # newer build's data, and the hub's copy has it no more.
            trace(name, "cache.other_build", was=was, now=profile_dict.get("chrome_version"))
            self._cache_drop(name)
            cached = None
        size, source, base = 0, {}, stamp  # base: the hub copy this session starts from
        if cached and (offline or (stamp and cached["stamp"] == stamp)):
            result = self._cache_take(name, cached, profile_dict, stale=offline)
            source, base = {"source": "cache", "stale": offline}, cached["stamp"]
            if offline:  # as its last open from the hub synced
                light = bool((read_meta(str(local)).get("sync") or {}).get("light"))
        else:
            try:
                # Light: over this PC's copy, or alone for a cookie job. A launch on a
                # PC without a copy (its first time there) takes the whole profile:
                # the hub's last full upload with today's cookies and storage.
                if light and (cached or profile_dict is None):
                    result, size = self._fetch_light(name, cached, profile_dict)
                    source = {"source": "light", "over_copy": bool(cached)}
                else:
                    result, size = self._fetch_into(name, local)
            except (OSError, ValueError) as e:  # URLError and IntegrityError included
                # A 4xx is the hub's answer (deleted, someone else's): not an outage.
                answered = isinstance(e, urllib.error.HTTPError) and e.code < 500
                if not cached or answered:
                    raise
                trace(name, "download.failed_using_cache", warn=True, error=e)
                result = self._cache_take(name, cached, profile_dict, stale=True)
                source, base = {"source": "cache", "stale": True}, cached["stamp"]
        trace(
            name,
            "download.unpacked",
            **source,
            engine=result.engine,
            os=result.os_type,
            chrome=result.chrome_version,
            last_close=read_meta(str(local)).get("packed"),
            **store_info(local),
        )
        self._profiles[name] = result
        # For _pack_cookies after a crash: recover() has only the folder.
        engine = {"os_type": result.os_type, "engine": result.engine}
        update_meta(str(local), profile={**engine, "chrome_version": result.chrome_version})
        # Sent with the upload: a hub copy changed since then is a conflict (hub.routes).
        update_meta(str(local), base_stamp=base)
        if not offline:  # how its close uploads (_upload); an offline open keeps the last
            update_meta(str(local), sync={"light": light, "full": full})
        # The pack this PC uploaded on its last close: its own store is as new.
        pack = local / COOKIES_GZ
        own = bool(cached) and pack.is_file() and cached.get("pack") == file_sha256(str(pack))
        try:
            self._restore_cookies(result, local, size, source, light, own)
        except IntegrityError as e:
            trace(name, "download.cookies_corrupt", warn=True, error=e)
            # Not left for recover() to upload: the hub keeps its own copy.
            shutil.rmtree(local, ignore_errors=True)
            raise
        trace(name, "download.done", seconds=round(time.monotonic() - started, 1))
        return result

    def _fetch_into(self, name: str, local: pathlib.Path) -> tuple[Profile, int]:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "bundle.zip")
            self._fetch_bundle(name, zip_path)
            size = os.path.getsize(zip_path)
            trace(name, "download.bundle", bytes=size, sha256=file_sha256(zip_path)[:16])
            shutil.rmtree(local, ignore_errors=True)
            ok, result = import_from_zip(zip_path, str(self.data_root))
        if not ok:
            trace(name, "download.unpack_failed", warn=True, error=result)
            raise RuntimeError(result)
        return result, size

    def _fetch_light(
        self, name: str, cached: dict | None, profile_dict: dict | None
    ) -> tuple[Profile, int]:
        """The hub's light bundle over this PC's copy, or alone (the browser makes
        the rest). The copy goes back to the cache if the bundle cannot be used."""
        local = self.data_root / name
        # Next to data_root: swap_in renames across them.
        with tempfile.TemporaryDirectory(dir=self.data_root.parent) as tmp:
            zip_path = os.path.join(tmp, "bundle.zip")
            self._fetch_bundle(name, zip_path, light=True)
            size = os.path.getsize(zip_path)
            sha = file_sha256(zip_path)[:16]
            trace(name, "download.bundle", light=True, bytes=size, sha256=sha)
            shutil.rmtree(local, ignore_errors=True)
            if cached:
                self._cache_take(name, cached, profile_dict, stale=False)
            try:
                return swap_in(zip_path, tmp, name, self.data_root), size
            except Exception:
                if cached and local.is_dir():
                    local.rename(self.cache_root / name)
                    record = json.dumps(cached)
                    (self.cache_root / f"{name}.json").write_text(record, encoding="utf-8")
                raise

    # --- this PC's copy of each profile (CACHE_DAYS) ----------------------------

    def _cache_get(self, name: str) -> dict | None:
        """The local copy's record, if it is this account's on this hub."""
        try:
            meta = json.loads((self.cache_root / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        mine = (meta.get("user"), meta.get("hub")) == (self.hub.user, self.hub.url)
        return meta if mine and (self.cache_root / name).is_dir() else None

    def cached_names(self) -> list[str]:
        """The profiles that can open from this PC while the hub is down."""
        if not self.cache_root.is_dir():
            return []
        return sorted(p.stem for p in self.cache_root.glob("*.json") if self._cache_get(p.stem))

    def _cache_take(self, name: str, cached: dict, profile_dict: dict, stale: bool) -> Profile:
        """Move the local copy into data_root: it is the profile's data until uploaded."""
        local = self.data_root / name
        shutil.rmtree(local, ignore_errors=True)
        (self.cache_root / name).rename(local)
        (self.cache_root / f"{name}.json").unlink(missing_ok=True)
        known = {f.name for f in dataclasses.fields(Profile)}
        trace(name, "download.from_cache", stale=stale, uploaded=cached.get("ts"))
        return Profile(**{k: v for k, v in profile_dict.items() if k in known})

    def _cache_put(self, name: str, local: pathlib.Path, stamp: str | None) -> None:
        """Keep the uploaded data here under the hub's stamp instead of deleting it."""
        self._cache_drop(name)
        profile = self._profiles.get(name)
        if not stamp or profile is None or not CACHE_DAYS:  # a hub too old to stamp
            shutil.rmtree(local, ignore_errors=True)
            return
        shutil.rmtree(local / CHECKPOINTS, ignore_errors=True)
        for root, dirs, _ in os.walk(local):  # caches: rebuilt on demand, often big
            for d in [d for d in dirs if d in _CACHE_DIRS]:
                shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                dirs.remove(d)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        kept = self.cache_root / name
        local.rename(kept)
        pack = kept / COOKIES_GZ
        record = {"stamp": stamp, "user": self.hub.user, "hub": self.hub.url, "ts": time.time()}
        record["pack"] = file_sha256(str(pack)) if pack.is_file() else None
        record["bytes"] = sum(f.stat().st_size for f in kept.rglob("*") if f.is_file())
        record["profile"] = profile.to_dict()
        (self.cache_root / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")
        trace(name, "cache.kept", stamp=stamp[:12], bytes=record["bytes"])
        self.prune_cache()

    def _cache_drop(self, name: str) -> None:
        shutil.rmtree(self.cache_root / name, ignore_errors=True)
        (self.cache_root / f"{name}.json").unlink(missing_ok=True)

    def prune_cache(self, everything: bool = False) -> None:
        """Drop copies unused for CACHE_DAYS, or of another account; all on `everything`.
        Then the least recently used while the copies take over CACHE_MAX_GB or the
        disk has under CACHE_MIN_FREE_GB free."""
        old = time.time() - CACHE_DAYS * 86400
        # Other accounts' copies on this PC go by age only (their sessions, unused).
        mine = self._cache_root is None and self.cache_base.is_dir()  # none saved yet
        others = self.cache_base.iterdir() if mine else ()
        for folder in [f for f in others if f.is_dir() and f != self.cache_root]:
            for record in folder.glob("*.json"):
                with contextlib.suppress(OSError, ValueError):
                    if json.loads(record.read_text(encoding="utf-8")).get("ts", 0) <= old:
                        shutil.rmtree(folder / record.stem, ignore_errors=True)
                        record.unlink(missing_ok=True)
        if not self.cache_root.is_dir():
            return
        kept = []
        for record in self.cache_root.glob("*.json"):
            meta = self._cache_get(record.stem)
            if everything or meta is None or meta.get("ts", 0) <= old:  # Windows: ~15 ms ticks
                self._cache_drop(record.stem)
            else:
                kept.append((meta.get("ts", 0), record.stem, meta.get("bytes") or 0))
        kept.sort()
        total = sum(size for _, _, size in kept)

        def full() -> bool:
            low = shutil.disk_usage(self.cache_root).free < CACHE_MIN_FREE_GB * 2**30
            return low or total > CACHE_MAX_GB * 2**30

        while kept and full():
            _, name, size = kept.pop(0)
            self._cache_drop(name)
            total -= size
            trace(name, "cache.dropped", reason="space", bytes=size)

    def local_profiles(self) -> list[dict]:
        """What the local panel lists: profiles with a copy here, open, or not uploaded."""
        running = self.bl.running_profile_names()
        names = set(self.cached_names()) | running | set(self._ops)
        if self.data_root.is_dir():
            names |= {d.name for d in self.data_root.iterdir() if d.is_dir()}
        out = []
        for name in sorted(names):
            cached = self._cache_get(name)
            known = self._profiles.get(name)
            config = known.to_dict() if known else (cached or {}).get("profile", {})
            state = self._ops.get(name) or (
                "live"
                if name in running
                else "pending"
                if (self.data_root / name).is_dir()
                else "idle"
            )
            out.append(
                {
                    "name": name,
                    "state": state,
                    "copy": cached["ts"] if cached else None,
                    "engine": config.get("engine"),
                    "os": config.get("os_type"),
                }
            )
        return out

    def open_offline(self, name: str) -> None:
        """From the tray while the hub is down: the local copy, uploaded on close
        once the hub is back (the lease follows the open browser then, touch())."""
        cached = self._cache_get(name)
        if cached is None or self.online:
            return
        say(get_string("agent_offline_opening", name=name))
        self.launch(cached["profile"], offline=True)

    def _extensions(self, wanted: list[dict]) -> list[str]:
        """The launch's extensions unpacked here, downloaded from the hub once per
        version and checked against the SHA-256 the hub sent."""
        cache = pathlib.Path(EXTENSIONS_DIR) / "unpacked"
        dirs = []
        for ext in wanted:
            target = cache / f"{ext['id']}-{ext['sha256'][:12]}"
            if (target / "manifest.json").exists():
                dirs.append(str(target.resolve()))
                continue
            with tempfile.TemporaryDirectory() as tmp:
                archive = os.path.join(tmp, "extension.zip")
                path = f"/extensions/{ext['id']}/file"
                with (
                    self.hub.call("GET", path, raw=True, timeout=300) as r,
                    open(archive, "wb") as f,
                ):
                    shutil.copyfileobj(r, f)
                if ext_files.sha256(archive) != ext["sha256"]:
                    raise IntegrityError(get_string("err_bundle_corrupt"))
                dirs.append(ext_files.unpack(archive, ext["id"], ext["sha256"], cache))
            say(get_string("agent_extension_ready", name=ext["name"]))
        return dirs

    def _fetch_bundle(self, name: str, zip_path: str, light: bool = False) -> None:
        """The profile's ZIP (or its light bundle) in pieces, checked against its
        SHA-256: the hub builds it while this polls, so no request comes near
        Cloudflare's 100 MB / 100 s."""
        base = f"/hub/bundle/{self.q(name)}/download"
        try:
            job = self.hub.call("POST", base + ("?light=1" if light else ""), b"{}")["id"]
        except urllib.error.HTTPError as e:
            if e.code not in OLD_HUB or light:  # a hub that asks for light serves it
                raise
            self._fetch_whole(name, zip_path)
            return
        try:
            while not (info := self.hub.call("GET", f"{base}/{job}"))["ready"]:
                time.sleep(1)
            digest = hashlib.sha256()
            with open(zip_path, "wb") as f:
                while (offset := f.tell()) < info["size"]:
                    path = f"{base}/{job}/part?offset={offset}"
                    with self.hub.call("GET", path, raw=True, timeout=120) as r:
                        part = r.read()
                    if not part:
                        raise IntegrityError(get_string("err_bundle_corrupt"))
                    f.write(part)
                    digest.update(part)
            if digest.hexdigest() != info["sha256"]:
                raise IntegrityError(get_string("err_bundle_corrupt"))
        finally:
            self._call_quietly("DELETE", f"{base}/{job}")

    def _fetch_whole(self, name: str, zip_path: str) -> None:
        """One request, for a hub older than downloads in pieces (a dev agent can
        visit any hub). Its SHA-256 header is checked when the hub sends one."""
        digest = hashlib.sha256()
        with (
            self.hub.call("GET", f"/hub/bundle/{self.q(name)}", raw=True, timeout=600) as r,
            open(zip_path, "wb") as f,
        ):
            while chunk := r.read(1 << 20):
                f.write(chunk)
                digest.update(chunk)
            expected = r.headers.get("X-Content-SHA256")
        if expected and expected.lower() != digest.hexdigest():
            raise IntegrityError(get_string("err_bundle_corrupt"))

    def _restore_cookies(
        self,
        profile: Profile,
        local: pathlib.Path,
        bundle: int = 0,
        source: dict | None = None,
        light: bool = False,
        own: bool = False,
    ) -> None:
        """Load the cookies packed on the last close into this PC's browser store.
        With light sync the pack is the profile's sessions on every engine: `own`
        (this PC packed it, its store is as new or newer) skips the import; any
        other pack first empties the store it lands on, this PC's copy's or the
        hub's (written on another PC, by its last full upload)."""
        name = profile.name
        text = read_cookies(str(local))  # IntegrityError: the launch is refused
        prior = read_meta(str(local)).get("restored") or {}
        if profile.engine != "chrome" and not light:
            # Camoufox's own store travels: a stale copy must never be uploaded
            # back and imported over newer cookies. Chrome's store does not travel
            # (Windows encrypts it per PC), so its pack stays until the close
            # replaces it: a failed export uploads the last good cookies, not none.
            for packed in (COOKIES_GZ, COOKIES_SHA):
                (local / packed).unlink(missing_ok=True)
        expected = len(json.loads(text)) if text else None
        restored = {"ts": time.time(), "pc": self.identity["pc"], "bundle_bytes": bundle}
        restored |= {"expected": expected, "cookies": 0, "error": "", **(source or {})}
        if not expected:
            # Chrome's own store is encrypted per PC: on another PC these sessions are gone.
            trace(name, "restore.nothing_packed", warn=profile.engine == "chrome")
            update_meta(str(local), restored=restored)
            return
        if light and own and not prior.get("error"):
            restored |= {"cookies": expected, "kept_store": True}
            trace(name, "restore.own_pack", expected=expected)
            update_meta(str(local), restored=restored)
            return
        if light:
            trace(name, "restore.store_cleared", files=drop_cookie_store(local))
        trace(name, "restore.start", expected=expected, domains=cookie_domains(text))
        try:
            count = cookies.import_cookies(
                name, profile.os_type, text, profile.engine, profile.chrome_version
            )
            restored["cookies"] = count
            trace(name, "restore.done", cookies=count, missing=expected - count)
            say(get_string("agent_cookies_restored", name=name, count=count))
        except cookies.CookieError as e:
            # The browser's own store still has the cookies this PC can read.
            restored["error"] = str(e)
            trace(name, "restore.failed", warn=True, expected=expected, error=e)
            say(get_string("agent_cookies_restore_failed", name=name, error=e))
        update_meta(str(local), restored=restored)

    def _pack_cookies(self, name: str, local: pathlib.Path, unexpected: bool = False) -> None:
        """Export the stopped profile's cookies as gzipped JSON plus SHA-256. After
        an unexpected close (crash, power cut), or when the export fails or comes
        out empty, the last verified checkpoint goes instead."""
        if unexpected and self._pack_checkpoint(name, local, "unexpected close"):
            return
        meta = read_meta(str(local))
        profile = self._profiles.get(name)
        if profile is None and meta.get("profile"):  # left by a crashed run
            profile = Profile(name=name, **meta["profile"])
        packed = {"ts": time.time(), "pc": self.identity["pc"], "cookies": 0, "error": ""}
        trace(name, "pack.start", **store_info(local))
        if profile is None:
            # Left by an agent older than sync.json's "profile": its store goes alone.
            packed["error"] = "skipped: left by an earlier run (engine unknown)"
            trace(name, "pack.skipped", warn=True, reason=packed["error"])
            update_meta(str(local), packed=packed)
            return
        restored = meta.get("restored") or {}
        try:
            text, count = cookies.export_cookies(
                name, profile.os_type, "json", profile.engine, profile.chrome_version
            )
            if restored.get("error"):
                text, kept = merge_cookies(text, read_cookies(str(local)))
                count += kept
                trace(name, "pack.merged", kept_from_last_pack=kept)
            pack_cookies(str(local), text)
            packed["cookies"] = count
            # Fewer than were restored on open: sessions dropped while it ran, or
            # the browser did not write its store before it closed.
            fewer = (restored.get("cookies") or 0) - count
            trace(
                name,
                "pack.done",
                warn=fewer > 0 or not count,
                cookies=count,
                restored_on_open=restored.get("cookies"),
                domains=cookie_domains(text),
            )
            say(get_string("agent_cookies_packed", name=name, count=count))
        except (cookies.CookieError, OSError, IntegrityError) as e:
            packed["error"] = str(e)
            kept = (local / COOKIES_GZ).exists()  # Chrome: the pack it opened with
            trace(name, "pack.failed", warn=True, error=e, uploads_last_pack=kept)
            say(get_string("agent_cookies_pack_failed", name=name, error=e))
        update_meta(str(local), packed=packed)
        if packed["cookies"]:
            # This close's cookies are newer than any checkpoint of the session.
            shutil.rmtree(local / CHECKPOINTS, ignore_errors=True)
        else:
            self._pack_checkpoint(name, local, packed["error"] or "no cookies", packed["error"])

    def _pack_checkpoint(self, name: str, local: pathlib.Path, why: str, error: str = "") -> bool:
        """Pack the newest verified checkpoint, if there is one."""
        found = last_verified(str(local))
        if found is None:
            trace(name, "pack.no_checkpoint", warn=True, reason=why)
            return False
        entry, text = found
        pack_cookies(str(local), text)
        packed = {"ts": time.time(), "pc": self.identity["pc"], "cookies": entry["cookies"]}
        packed |= {"error": error, "source": "checkpoint", "checkpoint_ts": entry["ts"]}
        update_meta(str(local), packed=packed)
        trace(name, "pack.from_checkpoint", reason=why, ts=entry["ts"], cookies=entry["cookies"])
        say(get_string("agent_cookies_packed", name=name, count=entry["cookies"]))
        return True

    def _sync(self, name: str, unexpected: bool = False) -> None:
        """Upload the profile's data and end the lease, retrying until the hub takes it."""
        with self.busy("syncing", name):
            self._sync_now(name, unexpected)

    def _sync_now(self, name: str, unexpected: bool = False) -> None:
        local = self.data_root / name
        started = time.monotonic()
        trace(name, "upload.start", pc=self.identity["pc"], user=self.hub.user)
        self._pack_cookies(name, local, unexpected)
        upload_id = secrets.token_hex(8)  # the same on every retry of this sync
        light = None  # as it was opened; True once the hub refuses it whole
        while True:
            try:
                done = self._upload(name, local, upload_id, light)
                if done.get("conflict"):
                    # Both versions are on the hub now; this one is not the hub's copy.
                    trace(name, "upload.conflict", warn=True, kept=done["conflict"])
                    say(get_string("agent_upload_conflict", name=name))
                    shutil.rmtree(local, ignore_errors=True)
                    self._profiles.pop(name, None)
                    return
                self._cache_put(name, local, done.get("stamp"))
                self._profiles.pop(name, None)
                trace(name, "upload.done", seconds=round(time.monotonic() - started, 1))
                say(get_string("agent_synced", name=name))
                return
            except urllib.error.HTTPError as e:
                trace(name, "upload.http_error", warn=True, code=e.code)
                if e.code == 413 and not light:
                    # Bigger than FOXPROFILE_HUB_MAX_BUNDLE_MB whole: its sessions,
                    # fingerprint and sites' storage go now as a light bundle; the rest
                    # stays on this PC and the hub keeps its last whole copy.
                    say(get_string("agent_upload_light_instead", name=name))
                    light = True
                    continue
                if e.code in (400, 404, 409, 413):
                    # Deleted on the hub, someone else holds it now, or too big even
                    # light: keep the local copy for an admin to recover by hand.
                    say(get_string("agent_upload_refused", name=name, code=e.code, path=local))
                    return
                # 401 included: retried with the new key once the operator signs in again.
                say(get_string("agent_upload_retry", name=name, error=e.code))
            except (OSError, urllib.error.URLError) as e:
                trace(name, "upload.error", warn=True, error=e)
                say(get_string("agent_upload_retry", name=name, error=e))
            time.sleep(RETRY_SECONDS)

    def _upload(
        self, name: str, local: pathlib.Path, upload_id: str = "", light: bool | None = None
    ) -> dict:
        """Send the profile's data; the hub's answer: its copy's new `stamp`, or the
        `conflict` it was kept as when the hub's copy changed since this one began.
        `light` True sends the light bundle whatever the open was."""
        meta = read_meta(str(local))
        sync = meta.get("sync") or {}
        if light is None:
            light = bool(sync.get("light")) and not sync.get("full")  # how it was opened
        with tempfile.TemporaryDirectory() as tmp:
            ok, zip_path = export_to_zip(Profile(name=name), str(local), tmp, True, light)
            if not ok:
                raise OSError(zip_path)
            bundle = f"/hub/bundle/{self.q(name)}"
            raw = {"Content-Type": "application/octet-stream"}
            sha = {"X-Content-SHA256": file_sha256(zip_path)}
            if base := meta.get("base_stamp"):
                sha |= {"X-Base-Stamp": base, "X-Upload-Id": upload_id or secrets.token_hex(8)}
            size = os.path.getsize(zip_path)
            raw["X-Bundle-Size"] = str(size)  # a hub refuses a too big one at its first piece
            parts = -(-size // PART_BYTES)
            digest = sha["X-Content-SHA256"][:16]
            trace(name, "upload.bundle", light=light, bytes=size, parts=parts, sha256=digest)
            with open(zip_path, "rb") as f:
                offset = 0
                while part := f.read(PART_BYTES):
                    path = f"{bundle}/part?offset={offset}"
                    try:
                        self.hub.call("PUT", path, part, timeout=120, headers=raw)
                    except urllib.error.HTTPError as e:
                        if offset or e.code not in OLD_HUB:
                            raise
                        # A hub older than uploads in pieces: the whole ZIP at once.
                        # A profile deleted on the hub answers 404 here too.
                        f.seek(0)
                        self.hub.call("PUT", f"{bundle}?release=1", f, timeout=600, headers=sha)
                        return {}
                    offset += len(part)
            done = self.hub.call(
                "PUT", f"{bundle}?release=1&chunked=1", b"", timeout=600, headers=sha
            )
            return done or {}

    def _status(self, name: str, ok: bool, error: str | None) -> None:
        body = json.dumps({"ok": ok, "error": error}).encode()
        self._call_quietly("POST", f"/hub/status/{self.q(name)}", body)

    def _call_quietly(self, method: str, path: str, data=None) -> None:
        try:
            self.hub.call(method, path, data)
        except (OSError, urllib.error.URLError) as e:
            say(get_string("agent_call_failed", path=path, error=e))

    # --- main loop -------------------------------------------------------------

    def recover(self) -> None:
        """Upload what a previous run left behind (crash, quit, power loss):
        any profile dir still here was never synced."""
        for local in sorted(self.data_root.iterdir()):
            if local.is_dir():
                say(get_string("agent_pending_upload", name=local.name))
                self._sync(local.name, unexpected=True)
        self.prune_cache()

    def run(self) -> None:
        self.report(force=True)  # clears what a previous run left on the hub
        try:
            self.recover()
        except Exception:
            # Logged, not fatal: without the loop below the agent never polls,
            # while its tray still says connected.
            logger.exception("Recovering what a previous run left failed")
        while not self.restart:
            running = ",".join(sorted(self.bl.running_profile_names()))
            builds = ",".join(fetch_installed_versions()) if self.identity["chrome_os"] else ""
            query = urllib.parse.urlencode(
                {
                    "running": running,
                    **self.identity,
                    "installer_platform": self.installer_platform if self.follow_updates else "",
                    "chrome_builds": builds,
                    "chrome_error": self.chrome_error,
                }
            )
            if self.hub.reachable is False:
                # A long poll answers late: offline mode ends as soon as the hub is back.
                with contextlib.suppress(OSError, ValueError):
                    self.hub.call("GET", "/health", timeout=10)
            try:
                resp = self.hub.call("GET", "/hub/poll?" + query, timeout=60)
            except (OSError, urllib.error.URLError) as e:
                if not (isinstance(e, urllib.error.HTTPError) and e.code == 401):
                    say(get_string("agent_unreachable", error=e))
                    self.status("agent_status_offline")
                time.sleep(RETRY_SECONDS)
                continue
            if self.hub.key:
                self.status("agent_status_connected", user=self.hub.label, host=_host(self.hub.url))
            if not resp:
                continue
            if resp["op"] == "launch":
                args = (
                    resp["profile"],
                    resp.get("extensions") or [],
                    resp.get("details"),
                    resp.get("stamp"),
                    False,
                    resp.get("sync") == "light",
                    bool(resp.get("full")),
                )
                threading.Thread(target=self.launch, args=args, daemon=True).start()
            elif resp["op"] == "stop":
                threading.Thread(target=self.stop, args=(resp["name"],), daemon=True).start()
            elif resp["op"] == "control":
                threading.Thread(target=self.control, args=(resp,), daemon=True).start()
            elif resp["op"] == "cookies":
                threading.Thread(target=self.cookie_job, args=(resp,), daemon=True).start()
            elif resp["op"] in ("proxy_check", "geo_check", "adspower_list", "adspower_fetch"):
                threading.Thread(target=self.check, args=(resp,), daemon=True).start()
            elif resp["op"] == "chrome_install":
                args = (resp["version"],)
                threading.Thread(target=self.install_chrome, args=args, daemon=True).start()
            elif resp["op"] == "update":
                if self.follow_updates:
                    self.update(resp["code"])
                elif self._skipped_update != resp["code"]:
                    self._skipped_update = resp["code"]
                    say(get_string("agent_update_skipped_dev", code=resp["code"]))
            elif resp["op"] == "installer_needed":
                if self.follow_updates:
                    force = bool(resp.get("force"))
                    newer = bool(resp.get("newer"))
                    threading.Thread(
                        target=self.install_update,
                        args=(force,),
                        kwargs={"newer": newer},
                        daemon=True,
                    ).start()
                else:
                    self.notify(get_string("agent_installer_needed"))

    @property
    def installer_platform(self) -> str:
        system = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "")
        return system + "-dev" if system and self.dev else system

    def install_update(self, force: bool = False, *, newer: bool = False) -> None:
        """Download and run the hub's installer for this agent's slot. It
        stops this agent and starts the new one (Windows asks for admin rights; on
        macOS the operator clicks through Installer). An installer already run once
        is not run again (unless `force`, asked from the panel): the hub may still offer an old one."""
        system = self.installer_platform
        if not system or not agent_code.installed_requirements():
            self.notify(get_string("agent_installer_needed"))
            return
        if not _secure(self.hub.url):
            self.notify(get_string("agent_update_needs_https"))
            self._installer_failed(get_string("agent_update_needs_https"))
            return
        try:
            offered = {i["platform"]: i for i in self.hub.call("GET", "/hub/installers") or []}
        except (OSError, urllib.error.URLError, ValueError) as e:
            self._installer_failed(e)
            return
        item = offered.get(system)
        stamp = f"{item['name']}:{item['size']}:{item['time']}" if item else ""
        tried = pathlib.Path("installer-tried.txt")
        if not item:
            self.notify(get_string("agent_installer_needed"))
            self._installer_failed(get_string("agent_installer_missing"))
            return
        if newer and not installers.newer_version(system, item["name"], self.identity["ver"]):
            return
        if not force and tried.exists() and tried.read_text(encoding="utf-8").strip() == stamp:
            self.notify(get_string("agent_installer_needed"))
            return
        say(get_string("agent_installer_downloading"))
        self.installer = {"state": "installing", "pct": None}
        self.report()
        target = pathlib.Path("installer") / pathlib.PurePath(item["name"]).name
        try:
            target.parent.mkdir(exist_ok=True)
            # Public, and from a bucket a redirect to a presigned URL that must not
            # get this agent's key.
            url = f"{self.hub.url}/api/v1/hub/installers/{system}"
            if newer:
                url += "?" + urllib.parse.urlencode({"name": item["name"]})
            request = urllib.request.Request(url, headers={"User-Agent": "FoxProfile-Agent"})
            with urllib.request.urlopen(request, timeout=600) as r:
                # The bucket's redirect must not drop to plain http either.
                if not _secure(r.geturl()):
                    self.notify(get_string("agent_update_needs_https"))
                    self._installer_failed(get_string("agent_update_needs_https"))
                    return
                total, done = int(r.headers.get("Content-Length") or 0), 0
                with open(target, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            pct = min(100, done * 100 // total)
                            self.installer = {"state": "installing", "pct": pct}
                            self.report()  # sent only when the percentage changes
            tried.write_text(stamp, encoding="utf-8")
            # By OS, not `system`: a dev agent's is "windows-dev".
            if sys.platform == "win32":
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                subprocess.Popen(
                    ["msiexec", "/i", str(target.resolve()), "/passive", "/norestart"],
                    creationflags=flags,
                    close_fds=True,
                )
            else:
                subprocess.Popen(["open", str(target.resolve())])
        except (OSError, urllib.error.URLError) as e:
            self._installer_failed(e)
            return
        self.installer = {"state": "installer_opened", "at": time.monotonic()}
        self.report()
        self.notify(get_string("agent_installer_opened"))

    def _installer_failed(self, error) -> None:
        """Logged here and shown in the panel's "Your PC" line until the next try."""
        say(get_string("agent_installer_failed", error=error))
        self.installer = {"state": "installer_failed", "error": str(error)[:300]}
        self.report()

    def update(self, code: str) -> None:
        """Unpack the hub's code for the installer's hook to load, then restart."""
        if not _secure(self.hub.url):
            if self._skipped_update != code:  # once per code, not on every poll
                self._skipped_update = code
                self.notify(get_string("agent_update_needs_https"))
            return
        say(get_string("agent_updating"))
        self.status("agent_status_updating")
        self.updating = True
        self.report()
        started = time.monotonic()
        logger.info("[update] downloading code %s from %s", code, self.hub.url)
        try:
            # A few MB: 60 s without a byte means the hub is not sending it.
            with self.hub.call("GET", "/hub/agent/code", timeout=60, raw=True) as resp:
                data = resp.read()
            took = time.monotonic() - started
            logger.info("[update] downloaded %d bytes in %.1f s", len(data), took)
            agent_code.unpack(data, code, pathlib.Path.cwd())
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            took = time.monotonic() - started
            logger.warning("[update] failed after %.1f s: %s", took, e)
            say(get_string("agent_update_failed", error=e))
            self.updating = False
            self.report()
            return
        logger.info("[update] unpacked %s: restarting", code)
        self.restart = True


def _secure(url: str) -> bool:
    """Whether code from `url` may be run: https, or this PC itself (local tests).
    Over plain http anyone on the network could hand every agent their own code."""
    # ponytail: transport only; Ed25519-signed updates would also cover a hijacked hub.
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https":
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    if parts.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        return False


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc


def _load_credentials() -> dict:
    try:
        return json.loads(CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_credentials(creds: dict) -> None:
    # ponytail: plain file in the user's own folder, like ~/.config tokens of other
    # CLIs; the OS keychain if operators ever share a Windows account.
    CREDENTIALS.write_text(json.dumps(creds, indent=2), encoding="utf-8")
    if os.name != "nt":
        CREDENTIALS.chmod(0o600)


def _single_instance(wait: float = 0):
    """A held lock file, or None when another agent already runs from this folder.
    `wait`: seconds to keep trying, for a restarted agent whose previous process
    is still on its way out."""
    deadline = time.monotonic() + wait
    while (lock := _try_lock()) is None and time.monotonic() < deadline:
        time.sleep(0.5)
    return lock


def _try_lock():
    f = open("agent.lock", "a")  # noqa: SIM115 - held for the process lifetime
    try:
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def _log_file() -> str:
    for h in logging.getLogger("foxprofile").handlers:
        if isinstance(h, logging.FileHandler):
            return h.baseFilename
    return os.path.abspath(LOG_DIR)


def open_path(path: str) -> None:
    """A file or folder with the system's own app (Explorer, Finder)."""
    if os.name == "nt":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


def open_logs() -> None:
    """The log in a window of its own (src/agent_logs.py), following new lines."""
    path = _log_file()
    if importlib.util.find_spec("tkinter") is None:  # Python built without Tk
        open_path(path)
        return
    env = {**os.environ, "PYTHONPATH": str(pathlib.Path(__file__).resolve().parent.parent)}
    subprocess.Popen([sys.executable, "-m", "src.agent_logs", path, current_language()], env=env)


class BrowserWall:
    """The browser wall (src/agent_wall.py, Windows only), one window at a time.

    Its stdin gets the browsers the agent runs, as they open and close
    ({"browsers": {name: runner pid}}), and the answers to its page actions.
    Its stdout asks for them: {"id", "name", "action", "params"}, run here
    through the launcher's control channel, so typing, clicks and links reach
    the browser without going through the hub."""

    # What a tile can do: look, click, scroll, type, load pages and switch tabs.
    ACTIONS = frozenset(
        {"viewport", "tabs", "tab_new", "tab_select", "navigate", "back", "reload",
         "click_at", "wheel", "keyboard_type", "press", "tab_close"}
    )  # fmt: skip

    def __init__(self, launcher, stop: Callable[[str], None] | None = None) -> None:
        self.bl = launcher
        # Closes a profile's browser and uploads its data (Agent.stop): the tile's ✕.
        self.stop = stop
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()  # self.proc
        self.write_lock = threading.Lock()  # lines to its stdin

    @staticmethod
    def supported() -> bool:
        return os.name == "nt" and importlib.util.find_spec("tkinter") is not None

    def open(self) -> None:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                self._send(self.proc, {"show": True})
                return
            env = {**os.environ, "PYTHONPATH": str(pathlib.Path(__file__).resolve().parent.parent)}
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "src.agent_wall", current_language()],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=env,
                text=True,
                encoding="utf-8",
            )
            proc = self.proc
        threading.Thread(target=self._feed, args=(proc,), daemon=True).start()
        threading.Thread(target=self._serve, args=(proc,), daemon=True).start()

    def close(self) -> None:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                with contextlib.suppress(OSError, ValueError):
                    self.proc.stdin.close()  # the end of stdin closes the window

    def _send(self, proc: subprocess.Popen, msg: dict) -> bool:
        with self.write_lock:
            try:
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                return True
            except (OSError, ValueError):  # the window was closed
                return False

    def _feed(self, proc: subprocess.Popen) -> None:
        sent = None
        while proc.poll() is None:
            pids = self.bl.session_pids()
            if pids != sent:
                if not self._send(proc, {"browsers": pids}):
                    return
                sent = pids
            time.sleep(1)

    def _serve(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            try:
                ask = json.loads(line)
            except ValueError:
                continue
            if isinstance(ask, dict) and "id" in ask:
                threading.Thread(target=self._run, args=(proc, ask), daemon=True).start()

    def _run(self, proc: subprocess.Popen, ask: dict) -> None:
        answer: dict = {"reply": ask["id"]}
        action, params = ask.get("action"), ask.get("params") or {}
        name = str(ask.get("name"))
        if action == "stop" and self.stop is not None:
            if name in self.bl.session_pids():
                self.stop(name)
                answer.update(ok=True, result={})
            else:
                answer.update(ok=False, error=get_string("err_browser_not_running"))
        elif action not in self.ACTIONS or not isinstance(params, dict):
            answer.update(ok=False, error=f"Unknown action '{action}'")
        else:
            try:
                result = self.bl.control(name, action, params, timeout=30)
                answer.update(ok=True, result=result)
            except BrowserControlError as e:
                answer.update(ok=False, error=str(e))
        self._send(proc, answer)


def camoufox_installed() -> bool:
    from camoufox.pkgman import installed_verstr

    try:
        installed_verstr()
        return True
    except Exception:
        return False


def ensure_browser(status) -> None:
    """Download Camoufox (~1.3 GB) on the first run: the installers ship the Chrome
    engine but not Camoufox, which lives in each user's cache. Progress goes to
    the tray as a percentage, the rest of fetch's output to the log."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "PYTHONPATH": root + os.pathsep + os.getenv("PYTHONPATH", "")}
    while not camoufox_installed():
        status("agent_status_downloading")
        say(get_string("agent_status_downloading"))
        shown = -1
        with open(_log_file(), "a", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "src.services.browser.camoufox_fetch"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                env=env,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                if not line.startswith("PROGRESS:"):
                    log.write(line)
                    continue
                done, total = (int(n) for n in line.split(":")[1:3])
                pct = done * 100 // total if total else 0
                if pct != shown:
                    shown = pct
                    status("agent_status_downloading_pct", pct=pct)
            code = proc.wait()
        if code == 0 and camoufox_installed():
            say(get_string("agent_browser_ready"))
            return
        say(get_string("agent_fetch_failed", code=code, seconds=RETRY_SECONDS * 6))
        time.sleep(RETRY_SECONDS * 6)


class App:
    """Signs the agent in, keeps it running and drives the tray icon."""

    def __init__(self, hub_url: str, creds: dict, dev: bool = False) -> None:
        self.dev = dev
        self.title = "FoxProfile Agent (dev)" if dev else "FoxProfile Agent"
        self.client = HubClient(
            hub_url or creds.get("hub", ""),
            creds.get("user", ""),
            creds.get("key", ""),
            creds.get("display", ""),
        )
        self.client.on_unauthorized = self._unauthorized
        self.agent = Agent(self.client, self.set_status, self.notify)
        self.panel = None  # agent_panel.LocalPanel, from work()
        self.wall = BrowserWall(
            self.agent.bl, lambda name: self.agent.stop(name, said="agent_stopped_wall")
        )
        # Run from source: no update hook would load the hub's code, so an
        # update would only restart into the same code, again and again.
        self.agent.follow_updates = (agent_code.INSTALLED / "BUILD").exists()
        self.agent.dev = dev
        self.ready = threading.Event()
        if self.client.key:
            self.ready.set()
        self.signin: SignIn | None = None
        self.lock = threading.Lock()
        self.icon = None
        self.status_text = get_string("agent_status_sign_in")

    def set_status(self, key: str, **kwargs) -> None:
        text = get_string(key, **kwargs)
        if text == self.status_text:
            return
        self.status_text = text
        if self.icon is not None:
            self.icon.title = self.title + " · " + text
            self.icon.update_menu()

    # --- sign-in -------------------------------------------------------------

    def sign_in(self, reopen: bool = True) -> None:
        """Start a browser sign-in, or bring the pending one back to the browser."""
        with self.lock:
            if self.signin is None or self.signin.finished:
                self.signin = SignIn(self.client.url, check_hub, who_is, redeem=redeem)
                threading.Thread(target=self._finish, args=(self.signin,), daemon=True).start()
                reopen = True
            url = self.signin.url
        if reopen:
            say(get_string("agent_authorize", url=url))
            webbrowser.open_new_tab(url)

    def change_hub(self) -> None:
        """Dev builds: sign in to another hub, starting on the hub page."""
        with self.lock:
            if self.signin is not None:
                self.signin.close()
            self.signin = SignIn(self.client.url, check_hub, who_is, ask_hub=True, redeem=redeem)
            threading.Thread(target=self._finish, args=(self.signin,), daemon=True).start()
            url = self.signin.url
        say(get_string("agent_authorize", url=url))
        webbrowser.open_new_tab(url)

    def _finish(self, signin: SignIn) -> None:
        result = signin.wait()
        if result is None:
            return
        if self.client.key and (result["user"], result["hub"]) != (
            self.client.user,
            self.client.url,
        ):
            # The old account's browsers sync with the old key before switching. Its
            # copies stay in its own folder (Agent.cache_root) for its next sign-in.
            self.agent.stop_all()
        self.client.url, self.client.user, self.client.key = (
            result["hub"],
            result["user"],
            result["key"],
        )
        self.client.display = result.get("display", "")
        _save_credentials(result)
        self.agent.report(force=True)
        say(get_string("agent_connected", url=self.client.url, user=self.client.label))
        self.set_status(
            "agent_status_connected", user=self.client.label, host=_host(self.client.url)
        )
        self.ready.set()

    def _unauthorized(self) -> None:
        if self.ready.is_set():
            say(get_string("agent_key_revoked"))
        self.ready.clear()
        self.set_status("agent_status_sign_in")
        self.sign_in(reopen=False)

    # --- running ---------------------------------------------------------------

    def _download(self) -> None:
        first_run = not camoufox_installed()

        def status(key: str, **kwargs) -> None:
            self.set_status(key, **kwargs)
            self.agent.browser_download = kwargs.get("pct", -1)
            self.agent.report()

        ensure_browser(status)
        if self.agent.browser_download is not None:
            self.agent.browser_download = None
            self.agent.report()
        if first_run:
            if self.ready.is_set():
                self.set_status(
                    "agent_status_connected", user=self.client.label, host=_host(self.client.url)
                )
            self.notify(get_string("agent_browser_ready"))

    def notify(self, text: str) -> None:
        if self.icon is not None and getattr(self.icon, "HAS_NOTIFICATION", False):
            with contextlib.suppress(Exception):
                self.icon.notify(text, "FoxProfile Agent")

    def work(self) -> None:
        from src.agent_panel import LocalPanel

        try:
            self.panel = LocalPanel(self.agent)
            self.panel.start()
            say(get_string("agent_local_panel", url=f"http://127.0.0.1:{self.panel.port}/"))
        except OSError as e:  # no loopback port: the agent works without it
            say(get_string("agent_local_panel_failed", error=e))
        # Downloading and signing in at the same time: the operator authorizes the
        # agent in the browser while the ~1.3 GB browser is still coming.
        download = threading.Thread(target=self._download, daemon=True)
        download.start()
        if self.ready.is_set():
            say(get_string("agent_connected", url=self.client.url, user=self.client.label))
        else:
            self.set_status("agent_status_sign_in")
            self.sign_in()  # _finish says when it is connected
        self.ready.wait()
        download.join()  # the hub's profiles need the browser
        if not os.getenv("FOXPROFILE_LANG"):
            # Speak the hub's language unless this PC picked one.
            with contextlib.suppress(OSError, ValueError):
                set_language(_request(self.client.url + "/api/v1/info").get("language", ""))
        while True:  # run() returns once an update is unpacked
            self.agent.run()
            self.restart_now()  # returns only if the updated agent could not start

    def restart_now(self) -> None:
        """Start the updated agent and end this one, from this thread: not through
        the tray's loop, which once did not stop after an update (23-nov), so the
        agent neither restarted nor quit and stopped polling. The new process waits
        for this one's lock (main, RESTART_WAIT)."""
        logger.info("[restart] closing the browsers")
        self.wall.close()  # its own process: _exit_now would leave it behind
        self.agent.bl.shutdown_all()  # what was open uploads on the next start
        try:
            child = _restart()
        except OSError:
            logger.exception("[restart] the updated agent did not start; this one goes on")
            self.agent.restart = self.agent.updating = False
            self.agent.report()
            return
        if self.icon is not None:
            with contextlib.suppress(Exception):
                self.icon.visible = False  # no dead icon left in the tray
        logger.info(
            "[restart] started the updated agent (pid %s); pid %s exits", child.pid, os.getpid()
        )
        _exit_now()

    def run_tray(self) -> bool:
        """Run in the tray until Quit; False when this system has no tray."""
        try:
            import pystray
            from PIL import Image
        except Exception:  # not installed (Linux) or no display server
            return False
        item = pystray.MenuItem
        menu = pystray.Menu(
            item(lambda _: self.status_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            item(
                lambda _: get_string(
                    "agent_menu_switch" if self.ready.is_set() else "agent_menu_sign_in"
                ),
                lambda: threading.Thread(target=self.sign_in, daemon=True).start(),
            ),
            item(
                lambda _: get_string("agent_menu_panel"),
                lambda: webbrowser.open(self.client.url),
                enabled=lambda _: bool(self.client.url),
            ),
            *(
                [item(lambda _: get_string("agent_menu_wall"), self.wall.open)]
                if BrowserWall.supported()
                else []
            ),
            *(
                [
                    item(
                        lambda _: get_string("agent_menu_change_hub"),
                        lambda: threading.Thread(target=self.change_hub, daemon=True).start(),
                    )
                ]
                if self.dev
                else []
            ),
            # Offline mode: the hub is unreachable, profiles open from this PC's copy.
            item(
                lambda _: get_string("agent_menu_local_panel"),
                lambda: webbrowser.open(self.panel.url),
                visible=lambda _: self.panel is not None and not self.agent.online,
            ),
            item(lambda _: get_string("agent_menu_logs"), open_logs),
            item(lambda _: get_string("agent_menu_cache"), self.open_cache),
            item(lambda _: get_string("agent_menu_quit"), self.quit),
        )
        self.icon = pystray.Icon("foxprofile-agent", Image.open(ICON), self.title, menu)

        def setup(icon) -> None:
            icon.visible = True
            threading.Thread(target=self.work, daemon=True).start()

        self.icon.run(setup=setup)  # main thread: required on macOS
        return True

    def open_cache(self) -> None:
        """This account's copies of its profiles (Agent.cache_root)."""
        folder = self.agent.cache_root
        folder.mkdir(parents=True, exist_ok=True)
        open_path(str(folder.resolve()))

    def quit(self) -> None:
        say(get_string("agent_stopping"))
        # Out even if the tray's loop does not end (it once did not, 23-nov):
        # nothing is lost, what was open uploads on the next start (recover).
        timer = threading.Timer(QUIT_GRACE, _exit_now, args=("[quit] still running: exiting",))
        timer.daemon = True
        timer.start()
        if self.signin is not None:
            self.signin.close()
        self.wall.close()
        self.agent.bl.shutdown_all()
        if self.icon is not None:
            self.icon.stop()


def _built(name: str) -> str:
    """A file the installer was built with: HUB_URL, CHANNEL (build-msi.sh / build-pkg.sh)."""
    with contextlib.suppress(OSError):
        return (agent_code.INSTALLED / name).read_text(encoding="utf-8").strip()
    return ""


def _built_hub() -> str:
    return _built("HUB_URL")


def _is_dev() -> bool:
    """A dev installer (AGENT_CHANNEL=dev), or the agent run from source."""
    return _built("CHANNEL") == "dev" or not (agent_code.INSTALLED / "BUILD").exists()


def start_hub(asked: str, creds: dict, built: str, dev: bool) -> tuple[str, dict]:
    """The hub to start with and the credentials still good for it.

    `asked` is --hub or FOXPROFILE_HUB_URL. A production agent stays on the hub it
    was built for; a dev agent keeps the last hub it signed in to, and the built
    one is only where it starts."""
    hub = asked.strip().rstrip("/")
    if not hub and not dev:
        hub = built
    if hub and creds.get("hub") not in (None, hub):
        creds = {}  # a key for another hub is no use here
    if not hub and not creds.get("hub"):
        hub = built
    return hub, creds


def main() -> None:
    parser = argparse.ArgumentParser(description="FoxProfile agent (runs hub profiles here)")
    parser.add_argument(
        "--hub",
        default=HUB_URL,
        help="Hub URL (default: FOXPROFILE_HUB_URL, then the one the installer was built for)",
    )
    parser.add_argument("--home", action="store_true", help="Run from the per-user data folder")
    parser.add_argument("--console", action="store_true", help="Stay in the terminal, no tray")
    args = parser.parse_args()
    setup_logging(LOG_DIR)
    restarted = os.environ.pop(RESTARTED, "") == "1"
    started = time.monotonic()
    lock = _single_instance(wait=RESTART_WAIT if restarted else 0)
    if restarted:
        took = time.monotonic() - started
        logger.info("[restart] pid %s started, lock %s after %.1f s", os.getpid(), bool(lock), took)
    if lock is None:
        say(get_string("agent_already_running"))
        return
    dev = _is_dev()
    hub_url, creds = start_hub(args.hub or "", _load_credentials(), _built_hub(), dev)
    app = App(hub_url, creds, dev)
    try:
        if args.console or not app.run_tray():
            app.work()
    except KeyboardInterrupt:
        say(get_string("agent_stopping"))
    finally:
        app.agent.bl.shutdown_all()


# Set for the agent _restart() starts: it waits for this one's lock.
RESTARTED = "FOXPROFILE_AGENT_RESTARTED"


def _restart() -> subprocess.Popen:
    """Start this agent again, with the code the update unpacked (the installer's
    hook picks it). Its own session, so launchd ending this job does not end it."""
    env = {**os.environ, RESTARTED: "1"}
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        return subprocess.Popen(sys.orig_argv, env=env, creationflags=flags)
    return subprocess.Popen(sys.orig_argv, env=env, start_new_session=True)


def _exit_now(why: str = "") -> None:
    """End the process at once: no thread or loop (the tray's) can hold it."""
    if why:
        logger.warning(why)
    logging.shutdown()
    os._exit(0)


if __name__ == "__main__":
    main()
