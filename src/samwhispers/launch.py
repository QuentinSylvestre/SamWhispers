"""How SamWhispers starts itself: from a source checkout or as an installed app.

An installed copy is one bundled program that plays every role (supervisor,
worker, overlay), so it is started by role name. A source copy goes through the
Python interpreter. Keep this module light: the installed app loads it before
anything that could fail.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

_CREATE_NO_WINDOW = 0x08000000  # Windows: run a console child without a window
_CREATE_NEW_PROCESS_GROUP = 0x00000200  # Windows: new process group (no parent Ctrl+C)

# Import-based on purpose: `python -m` breaks the tray icon on Windows, because
# runpy's fresh __main__ namespace stops pystray's message pump.
_SUPERVISOR_CODE = "import sys; from samwhispers.supervisor import main; main()"


def is_installed() -> bool:
    """Whether this is the installed (bundled) app rather than a source copy."""
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """Folder holding the files bundled with the installed app."""
    return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))


def app_path() -> str:
    """The file that starts the installed app.

    An AppImage is mounted at a new place on each run, and the mount goes away
    with the process, so use the AppImage file itself.
    """
    return os.environ.get("APPIMAGE") or sys.executable


def python_launcher() -> str:
    """Interpreter to run the supervisor with (pythonw: no console window flash)."""
    if sys.platform == "win32":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if pythonw.exists():
            return str(pythonw)
    return sys.executable


def supervisor_command(*args: str, python: str | None = None) -> list[str]:
    if is_installed():
        return [app_path(), *args]
    return [python or python_launcher(), "-c", _SUPERVISOR_CODE, *args]


def worker_command(*args: str) -> list[str]:
    if is_installed():
        return [sys.executable, "worker", *args]
    return [sys.executable, "-m", "samwhispers", "worker", *args]


def overlay_command() -> list[str]:
    if is_installed():
        return [sys.executable, "overlay"]
    return [sys.executable, "-m", "samwhispers.overlay"]


def spawn_background(cmd: list[str]) -> None:
    """Start a program that outlives this one, without a console window."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["creationflags"] = _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW
        kwargs["startupinfo"] = si
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def leave_old_version_folder() -> None:
    """Move out of a folder that goes away (Linux).

    An update starts the new version in the folder where the old one was mounted.
    """
    try:
        gone = os.getcwd().startswith("/tmp/.mount_")
    except OSError:
        gone = True
    if gone:
        os.chdir(Path.home())


def find_bundled_libraries() -> None:
    """Let Python packages find the libraries in the bundle (Linux).

    sounddevice asks for PortAudio by name. That only searches the system, where
    most desktops don't have it.
    """
    from ctypes import util

    search_system = util.find_library

    def find_library(name: str) -> str | None:
        bundled = sorted(bundle_dir().glob(f"lib{name}.so*"))
        return str(bundled[0]) if bundled else search_system(name)

    util.find_library = find_library


def use_system_libraries() -> None:
    """Stop programs we start from loading the bundled libraries (Linux).

    The bundle puts its own folder in LD_LIBRARY_PATH. This process has already
    read it, but the browser, xclip or the speech engine would inherit it, and
    after an update it names a folder that is gone. Our own program, started
    again as the worker or the overlay, must then set it up itself.
    """
    if sys.platform == "linux":
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    original = os.environ.pop("LD_LIBRARY_PATH_ORIG", "")
    # After an update, "original" is what the previous version left behind
    kept = [p for p in original.split(":") if p and not p.startswith("/tmp/.mount_")]
    if kept:
        os.environ["LD_LIBRARY_PATH"] = ":".join(kept)
    else:
        os.environ.pop("LD_LIBRARY_PATH", None)
