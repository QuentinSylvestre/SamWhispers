"""Updates of the installed app, through Velopack and GitHub Releases.

A source copy never updates itself. Keep the imports light: after a start that
failed, ``update_before_start`` runs before the rest of the app is loaded.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from samwhispers import __version__, launch
from samwhispers.history import resolve_data_dir

log = logging.getLogger("samwhispers.updates")

REPOSITORY = "https://github.com/QuentinSylvestre/SamWhispers"
_DAY = 24 * 3600.0
_EARLY_CHECK_TIMEOUT = 20.0
_EARLY_DOWNLOAD_TIMEOUT = 300.0


# Identifies the app to Velopack. On Windows it is installed in
# %LocalAppData%\<PACK_ID>, which must differ from the data folder (samwhispers):
# that one would be deleted with the app. Changing it cuts existing installs off.
PACK_ID = "QuentinSylvestre.SamWhispers"
_LINUX_PACKAGES = Path("/var/tmp/velopack")  # Velopack's choice


def packages_are_safe() -> bool:
    """Whether only this user can put packages where Velopack installs them from.

    On Linux that is a folder every user of the computer can create first.
    """
    if sys.platform == "win32":
        return True  # in the user's own profile
    try:
        for folder in (
            _LINUX_PACKAGES, _LINUX_PACKAGES / PACK_ID, _LINUX_PACKAGES / PACK_ID / "packages",
        ):
            folder.mkdir(mode=0o700, exist_ok=True)
            info = folder.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o022
            ):
                return False
    except OSError:
        return False
    return True


def _manager() -> Any:
    if not packages_are_safe():
        raise RuntimeError(f"Another user of this computer controls {_LINUX_PACKAGES}")
    import velopack  # type: ignore[import-not-found,unused-ignore]

    # For tests: a folder or address holding the packages
    source = os.environ.get("SAMWHISPERS_UPDATE_SOURCE")
    return velopack.UpdateManager(source or velopack.GithubSource(REPOSITORY))


# --- Recovering from a version that doesn't start ---------------------------


def _start_marker() -> Path:
    return resolve_data_dir() / "installed" / "starting.json"


def _tried_version() -> str | None:
    """The version that was last installed because of a failed start."""
    try:
        return str(json.loads(_start_marker().read_text(encoding="utf-8"))["tried"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mark_starting(tried: str | None = None) -> None:
    content = {"version": __version__, "tried": tried or _tried_version()}
    try:
        _start_marker().parent.mkdir(parents=True, exist_ok=True)
        _start_marker().write_text(json.dumps(content), encoding="utf-8")
    except OSError:
        pass  # only costs the early check


def mark_started() -> None:
    """The app works (or was closed normally): no early check next time."""
    try:
        _start_marker().unlink(missing_ok=True)
    except OSError:
        pass


def update_before_start(args: list[str]) -> None:
    """If the last start failed, install a newer version now if there is one.

    A version too broken to show its settings page could never update itself
    otherwise. Doesn't return when it installs one: the app is restarted.
    """
    if not _start_marker().exists():
        return
    log.warning("The last start did not succeed: looking for a newer version first")
    found: list[Any] = []

    def check() -> None:
        manager = _manager()
        info = manager.check_for_updates()
        if info is not None and str(info.TargetFullRelease.Version) == _tried_version():
            log.warning("Version %s was tried already", info.TargetFullRelease.Version)
        elif info is not None:
            found.append((manager, info.TargetFullRelease))
            manager.download_updates(info)
            found.append(True)

    error: list[BaseException] = []

    def run() -> None:
        try:
            check()
        except BaseException as exc:  # velopack may raise its own kinds
            error.append(exc)

    thread = threading.Thread(target=run, daemon=True, name="early-update")
    thread.start()
    thread.join(_EARLY_CHECK_TIMEOUT)
    if found:
        thread.join(_EARLY_DOWNLOAD_TIMEOUT)
    if len(found) < 2:
        log.info("No newer version installed (%s)", error[0] if error else "none found in time")
        return
    manager, release = found[0]
    log.info("Installing version %s", release.Version)
    # If that fails, this version is started again, and must not try forever
    mark_starting(tried=str(release.Version))
    manager.apply_updates_and_restart_with_args(release, args)


# --- While the app runs ------------------------------------------------------


class Updater:
    """Checks at startup and daily, downloads, and restarts only when asked to."""

    def __init__(
        self,
        is_busy: Callable[[], bool],
        quit_app: Callable[[], None],
        on_ready: Callable[[str], None],
    ) -> None:
        self._is_busy = is_busy
        self._quit_app = quit_app
        self._on_ready = on_ready
        self._listeners: list[Callable[[], None]] = []
        self._lock = threading.Lock()
        self._check_now = threading.Event()
        self._manager: Any = None
        self._release: Any = None
        self._state: dict[str, Any] = {
            "state": "idle",  # idle, checking, downloading, ready, restarting
            "progress": 0,
            "available": None,
            "notes": "",
            "last_check": None,
            "error": None,
        }

    def on_change(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {**self._state, "supported": launch.is_installed()}

    @property
    def ready_version(self) -> str | None:
        with self._lock:
            return self._state["available"] if self._state["state"] == "ready" else None

    def _set(self, **fields: Any) -> None:
        with self._lock:
            changed = any(self._state[k] != v for k, v in fields.items() if k != "progress")
            self._state.update(fields)
        if changed:
            for callback in self._listeners:
                try:
                    callback()
                except Exception:
                    log.debug("Update listener failed", exc_info=True)

    def start(self) -> None:
        if launch.is_installed():
            threading.Thread(target=self._loop, daemon=True, name="updates").start()

    def check(self) -> None:
        """Look for a newer version now (in the background)."""
        with self._lock:
            if self._state["state"] in ("idle", "ready"):
                self._state["state"] = "checking"
        self._check_now.set()

    def _loop(self) -> None:
        while True:
            self._check_now.clear()
            self._check_once()
            self._check_now.wait(_DAY)

    def _check_once(self) -> None:
        if self.status()["state"] == "restarting":
            return
        self._set(state="checking", error=None)
        try:
            if self._manager is None:
                self._manager = _manager()
            info = self._manager.check_for_updates()
            if info is None:
                log.info("Version %s is the latest", __version__)
                if self._release is None:
                    self._set(state="idle", available=None, notes="")
                else:  # downloaded earlier
                    self._set(state="ready")
            else:
                release = info.TargetFullRelease
                version = str(release.Version)
                if self._release is None or str(self._release.Version) != version:
                    self._set(
                        state="downloading", available=version, progress=0,
                        notes=str(getattr(release, "NotesMarkdown", "") or ""),
                    )
                    self._manager.download_updates(info, lambda p: self._set(progress=int(p)))
                    self._release = release
                    log.info("Version %s is downloaded", version)
                    self._set(state="ready")
                    self._on_ready(version)
                else:
                    self._set(state="ready")
        except Exception as exc:
            log.warning("Update check failed: %s", exc)
            self._set(state="ready" if self._release else "idle", error=str(exc))
        finally:
            self._set(last_check=time.time())

    def restart_to_update(self, args: list[str]) -> None:
        """Install the downloaded version once this process ends, and end it."""
        if self._is_busy():
            raise RuntimeError(
                "A dictation or a download is under way. Try again when it is finished."
            )
        with self._lock:
            if self._release is None or self._state["state"] != "ready":
                raise ValueError("No update is ready")
            self._state["state"] = "restarting"  # once only
        log.info("Restarting to install version %s", self._release.Version)
        try:
            self._manager.wait_exit_then_apply_updates(
                self._release, silent=True, restart=True, restart_args=args
            )
        except Exception as exc:
            self._set(state="ready", error=str(exc))
            raise RuntimeError(f"The update could not be started: {exc}") from exc
        self._quit_app()
