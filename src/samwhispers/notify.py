"""Cross-platform desktop notifications."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from typing import Any

log = logging.getLogger("samwhispers")

# When a pystray Icon is running, register it here so Windows notifications
# use the existing tray icon instead of spawning a PowerShell NotifyIcon.
_tray_icon: Any = None


def set_tray_icon(icon: Any) -> None:
    """Register the active pystray Icon for native notifications."""
    global _tray_icon
    _tray_icon = icon


def notify(title: str, message: str, on_click_url: str | None = None) -> None:
    """Show a desktop notification. Logs warning on failure, never raises."""
    try:
        from samwhispers.wsl import is_wsl

        if is_wsl() or sys.platform == "win32":
            _notify_windows(title, message, on_click_url)
        else:
            _notify_linux(title, message, on_click_url)
    except Exception:
        log.warning("Desktop notification failed (title=%r)", title)


def check_notify_available() -> bool:
    """Check if the notification backend is available."""
    from samwhispers.wsl import is_wsl

    if is_wsl() or sys.platform == "win32":
        return True  # PowerShell is always available on Windows/WSL
    return shutil.which("notify-send") is not None


def _notify_linux(title: str, message: str, on_click_url: str | None = None) -> None:
    cmd = ["notify-send", "--app-name=SamWhispers", title, message]
    if on_click_url:
        threading.Thread(
            target=_notify_linux_with_link, args=(cmd, on_click_url), daemon=True, name="notify"
        ).start()
    else:
        subprocess.run(cmd, check=True, timeout=5, capture_output=True)


def _notify_linux_with_link(cmd: list[str], url: str) -> None:
    """Show a notification and wait, as long as it is there, for a click on it."""
    try:
        try:
            clicked = subprocess.run(
                [*cmd, "--action=default=Open"], check=True, capture_output=True, text=True
            )
        except subprocess.CalledProcessError:  # before libnotify 0.8: no buttons
            subprocess.run(cmd, check=True, timeout=5, capture_output=True)
            return
        if "default" in clicked.stdout:
            webbrowser.open(url)
    except Exception:
        log.warning("Desktop notification failed (url=%r)", url)


def _notify_windows(title: str, message: str, on_click_url: str | None = None) -> None:
    from samwhispers.wsl import is_wsl

    # Use pystray's built-in notify (no extra icon, no subprocess)
    if not is_wsl() and _tray_icon is not None:
        try:
            _tray_icon.notify(message, title)
            return
        except Exception:
            pass  # Fall through to PowerShell

    if is_wsl():
        from samwhispers.wsl import find_windows_exe

        ps = find_windows_exe("powershell.exe")
    else:
        ps = "powershell.exe"
    if not ps:
        log.warning("powershell.exe not found, cannot show notification")
        return
    # Pass data via environment variables to avoid PowerShell injection
    if on_click_url:
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$n = New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon = [System.Drawing.SystemIcons]::Information;"
            "$n.Visible = $true;"
            "$n.Add_BalloonTipClicked({Start-Process $env:SW_URL});"
            "$n.ShowBalloonTip(5000, $env:SW_TITLE, $env:SW_MSG, 'Info');"
            "Start-Sleep -Milliseconds 5100;"
            "$n.Dispose()"
        )
        env = {**os.environ, "SW_TITLE": title, "SW_MSG": message, "SW_URL": on_click_url}
    else:
        script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$n = New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon = [System.Drawing.SystemIcons]::Information;"
            "$n.Visible = $true;"
            "$n.ShowBalloonTip(3000, $env:SW_TITLE, $env:SW_MSG, 'Info');"
            "Start-Sleep -Milliseconds 3100;"
            "$n.Dispose()"
        )
        env = {**os.environ, "SW_TITLE": title, "SW_MSG": message}
    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if not is_wsl():
        popen_kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    subprocess.Popen(
        [ps, "-NoProfile", "-WindowStyle", "Hidden", "-c", script],
        **popen_kwargs,
    )
