"""Install/manage a login-autostart entry for the supervisor.

Cross-platform: a systemd *user* service on Linux (a desktop autostart entry for
the installed app), a per-user Startup-folder shortcut on Windows (no admin /
Task Scheduler needed -- the latter is blocked on many managed machines). A
source copy and an installed one each have their own entry. ``enable``/``disable`` only manage the autostart
entry (they don't launch or kill the app); ``start``/``stop`` control a running
background instance; run it in the foreground with ``samwhispers-supervisor``.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from samwhispers import launch

SERVICE_NAME = "samwhispers"
INSTALLED_NAME = "samwhispers-app"


def entry_name() -> str:
    """Name of this copy's own login entry."""
    return INSTALLED_NAME if launch.is_installed() else SERVICE_NAME


def supervisor_command() -> str:
    """Command that launches the supervisor.

    On Windows, use ``pythonw`` so no console window appears (at logon or when
    launched detached). On Linux, prefer the installed console script.
    """
    if sys.platform == "win32":
        python = sys.executable
        pythonw = Path(python).with_name("pythonw.exe")
        exe = str(pythonw) if pythonw.exists() else python
        return f'"{exe}" -m samwhispers.supervisor --foreground'
    exe = shutil.which("samwhispers-supervisor")
    if exe:
        quoted = f'"{exe}"' if " " in exe else exe
        return f"{quoted} --foreground"
    return f'"{sys.executable}" -m samwhispers.supervisor --foreground'


# --- Linux (systemd user service) -----------------------------------------


def systemd_unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{SERVICE_NAME}.service"


def systemd_unit_text(exec_start: str) -> str:
    return (
        "[Unit]\n"
        "Description=SamWhispers voice-to-text (tray + worker)\n"
        "After=graphical-session.target\n"
        "PartOf=graphical-session.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=graphical-session.target\n"
    )


def desktop_entry_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart" / f"{INSTALLED_NAME}.desktop"


def _enable_desktop_entry() -> None:
    """Start the AppImage with the desktop session.

    Not a systemd service: systemd would end the updater together with the app
    it has to replace and restart.
    """
    command = launch.supervisor_command("--foreground")
    # Quoting rules of the desktop entry format; "%" starts a field code
    quoted = "".join("\\" + c if c in '\\"`$' else c for c in command[0]).replace("%", "%%")
    # The value itself is unescaped once more when the file is read
    quoted = quoted.replace("\\", "\\\\")
    path = desktop_entry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=SamWhispers\n"
        f'Exec="{quoted}" {" ".join(command[1:])}\n'
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )


def _enable_linux() -> None:
    if launch.is_installed():
        _enable_desktop_entry()
        return
    path = systemd_unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(systemd_unit_text(supervisor_command()), encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    # Best-effort: make the session display available to the user service.
    subprocess.run(
        ["systemctl", "--user", "import-environment", "DISPLAY", "XAUTHORITY"], check=False
    )
    subprocess.run(["systemctl", "--user", "enable", f"{SERVICE_NAME}.service"], check=True)
    print("Autostart configured (starts at next login). Run now with: samwhispers")


def _disable_linux() -> None:
    if launch.is_installed():
        desktop_entry_path().unlink(missing_ok=True)
        return
    subprocess.run(["systemctl", "--user", "disable", f"{SERVICE_NAME}.service"], check=False)
    systemd_unit_path().unlink(missing_ok=True)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print("Autostart removed (a running instance keeps running; quit it from the tray).")


def _start_linux() -> None:
    subprocess.run(["systemctl", "--user", "start", f"{SERVICE_NAME}.service"], check=True)
    print("Started.")


def _stop_linux() -> None:
    subprocess.run(["systemctl", "--user", "stop", f"{SERVICE_NAME}.service"], check=False)
    print("Stopped.")


def _status_linux() -> None:
    subprocess.run(["systemctl", "--user", "status", f"{SERVICE_NAME}.service"], check=False)


# --- Windows (Startup folder shortcut) ------------------------------------
#
# A Task Scheduler task needs permissions that managed/corporate machines often
# deny ("Access is denied"). A shortcut in the per-user Startup folder runs at
# logon with no admin rights and no policy exception.

# Find our supervisor process precisely (don't touch other pythonw apps).
_FIND_PROC = (
    "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
    "Where-Object { $_.CommandLine -like '*samwhispers.supervisor*' }"
)


def _windows_command() -> list[str]:
    """Command that launches the supervisor with no console window."""
    if launch.is_installed():
        return launch.supervisor_command("--foreground")
    script = shutil.which("samwhispers-supervisor")
    if script:
        pythonw = Path(script).with_name("pythonw.exe")  # <venv>/Scripts/pythonw.exe
        if pythonw.exists():
            return launch.supervisor_command("--foreground", python=str(pythonw))
        if not Path(sys.executable).with_name("pythonw.exe").exists():
            return [script, "--foreground"]  # shows a brief window
    return launch.supervisor_command("--foreground")


def _windows_target_and_args() -> tuple[str, str]:
    """The same command as a shortcut wants it: a program and one argument string."""
    target, *args = _windows_command()
    return target, subprocess.list2cmdline(args)


def _startup_shortcut() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return (
        Path(appdata)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / f"{entry_name()}.lnk"
    )


def _ps_quote(value: str) -> str:
    """Quote a string for a PowerShell single-quoted literal."""
    return "'" + value.replace("'", "''") + "'"


def _run_powershell(script: str, check: bool) -> None:
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], check=check)


def _project_root() -> str:
    """Best-effort project root: directory containing config.toml or the venv parent."""
    if launch.is_installed():
        return str(Path.home())
    from samwhispers.config import find_config

    cfg = find_config()
    if cfg:
        return str(cfg.parent.resolve())
    # Fall back to venv's parent (venv is typically at <project>/.venv/)
    venv = Path(sys.prefix)
    if venv.name.startswith(".venv"):
        return str(venv.parent.resolve())
    return str(Path.cwd())


def _create_startup_shortcut() -> None:
    lnk = _startup_shortcut()
    lnk.parent.mkdir(parents=True, exist_ok=True)
    target, args = _windows_target_and_args()
    work_dir = _project_root()
    script = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut(" + _ps_quote(str(lnk)) + ");"
        "$s.TargetPath=" + _ps_quote(target) + ";"
        "$s.Arguments=" + _ps_quote(args) + ";"
        "$s.WorkingDirectory=" + _ps_quote(work_dir) + ";"
        "$s.Save()"
    )
    _run_powershell(script, check=True)


def _enable_windows() -> None:
    _create_startup_shortcut()
    print(f"Autostart configured (starts at next login): {_startup_shortcut()}")
    print("Run now with: samwhispers")


def _disable_windows() -> None:
    _startup_shortcut().unlink(missing_ok=True)
    print("Autostart removed (a running instance keeps running; quit it from the tray).")


def _start_windows() -> None:
    launch.spawn_background(_windows_command())
    print("Started.")


def _stop_windows() -> None:
    _run_powershell(
        _FIND_PROC + " | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }", check=False
    )
    print("Stopped.")


def _status_windows() -> None:
    lnk = _startup_shortcut()
    print(f"Startup shortcut: {'present' if lnk.exists() else 'absent'} ({lnk})")
    _run_powershell(
        _FIND_PROC + " | Select-Object ProcessId,CommandLine | Format-List", check=False
    )


def _dispatch(action: str) -> None:
    linux = {
        "enable": _enable_linux,
        "disable": _disable_linux,
        "start": _start_linux,
        "stop": _stop_linux,
        "status": _status_linux,
    }
    windows = {
        "enable": _enable_windows,
        "disable": _disable_windows,
        "start": _start_windows,
        "stop": _stop_windows,
        "status": _status_windows,
    }
    table = windows if sys.platform == "win32" else linux
    table[action]()


# --- Public API (used by the CLI and the web UI) --------------------------


def is_supported() -> bool:
    """Whether autostart can be managed automatically on this platform."""
    return sys.platform in ("win32", "linux")


def is_enabled() -> bool:
    """Whether autostart is currently configured."""
    try:
        if sys.platform == "win32":
            return _startup_shortcut().exists()
        if sys.platform == "linux" and launch.is_installed():
            return desktop_entry_path().exists()
        if sys.platform == "linux":
            result = subprocess.run(
                ["systemctl", "--user", "is-enabled", f"{SERVICE_NAME}.service"],
                capture_output=True,
                text=True,
                check=False,
            )
            return result.stdout.strip() == "enabled"
    except Exception:
        return False
    return False


def enable() -> None:
    """Configure autostart at login (does not launch the app)."""
    _dispatch("enable")


def disable() -> None:
    """Remove the autostart entry (does not stop a running instance)."""
    _dispatch("disable")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="samwhispers-autostart",
        description="Install/manage launching SamWhispers at login.",
    )
    parser.add_argument("action", choices=["enable", "disable", "start", "stop", "status"])
    args = parser.parse_args()
    if sys.platform not in ("win32", "linux"):
        print(
            f"Autostart is not automated for {sys.platform}; see docs/STARTUP.md "
            "(launchd) for macOS."
        )
        raise SystemExit(1)
    try:
        _dispatch(args.action)
    except FileNotFoundError as exc:
        raise SystemExit(f"Required tool not found: {exc}")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Command failed: {exc}")


if __name__ == "__main__":
    main()
