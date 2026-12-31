"""System tray icon for the supervisor.

Thin wrapper over ``pystray`` (with ``Pillow`` for the icon image). All
third-party imports are lazy so the module imports cleanly on headless hosts;
``tray_available()`` reports whether a tray can actually be shown.
"""

from __future__ import annotations

import logging
import queue
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from samwhispers.supervisor import WorkerState, WorkerSupervisor
from samwhispers.notify import notify, set_tray_icon

if TYPE_CHECKING:
    from samwhispers.updates import Updater

log = logging.getLogger("samwhispers.tray")

# Icon dot colour per state: blue=starting, green=running, amber=paused, grey=stopped.
# Used only as a fallback when the bundled PNG artwork cannot be loaded.
_COLORS: dict[WorkerState, tuple[int, int, int]] = {
    WorkerState.STARTING: (45, 108, 223),
    WorkerState.RUNNING: (0, 220, 0),
    WorkerState.PAUSED: (255, 193, 7),
    WorkerState.STOPPED: (158, 158, 158),
}

# Map each worker state to one of the bundled tray artwork variants:
# running=green, paused=amber, stopped=red, starting=grey.
_TRAY_ASSET: dict[WorkerState, str] = {
    WorkerState.RUNNING: "running",
    WorkerState.PAUSED: "warning",
    WorkerState.STOPPED: "error",
    WorkerState.STARTING: "not_running",
}

_TRAY_DIR = Path(__file__).parent / "assets" / "tray"
# Sizes available on disk for each tray variant (see assets/tray/<state>/).
_TRAY_SIZES = (16, 20, 24, 32, 48, 64, 128, 256)
_image_cache: dict[tuple[WorkerState, int], Any] = {}


def tray_available() -> bool:
    """Return True if a tray icon can be shown.

    On Linux, importing pystray eagerly connects to the X display and raises
    (e.g. ``Xlib.error.DisplayNameError``) when none is present, so any
    exception here means "no tray", not just a missing package.
    """
    try:
        import PIL  # noqa: F401
        import pystray  # type: ignore[import-untyped] # noqa: F401
    except Exception:
        return False
    return True


def _draw_dot(state: WorkerState, size: int) -> Any:
    """Render a simple coloured-dot icon (fallback when artwork is unavailable)."""
    from PIL import Image, ImageDraw

    color = _COLORS.get(state, _COLORS[WorkerState.STOPPED])
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    margin = size // 8
    draw.ellipse((margin, margin, size - margin, size - margin), fill=color)
    return image


def _make_image(state: WorkerState, size: int = 64) -> Any:
    """Return the tray icon for ``state``, loading bundled artwork when possible.

    Falls back to a coloured dot if the PNG cannot be read (e.g. missing asset
    or a Pillow without PNG support), so the tray never fails to render.
    """
    cached = _image_cache.get((state, size))
    if cached is not None:
        return cached

    from PIL import Image

    variant = _TRAY_ASSET.get(state, "not_running")
    asset_size = min(_TRAY_SIZES, key=lambda s: (s < size, abs(s - size)))
    path = _TRAY_DIR / variant / f"samwhispers-tray-{variant}-{asset_size}.png"
    try:
        image = Image.open(path).convert("RGBA")
        if image.size != (size, size):
            image = image.resize((size, size), Image.Resampling.LANCZOS)
    except Exception:
        log.debug("Falling back to drawn tray icon (could not load %s)", path, exc_info=True)
        image = _draw_dot(state, size)

    _image_cache[(state, size)] = image
    return image


def run_tray(
    supervisor: WorkerSupervisor,
    settings_url: str | None = None,
    stop_event: Any = None,
    updater: Updater | None = None,
    restart_args: list[str] | None = None,
) -> None:
    """Run the tray icon loop on the calling (main) thread; blocks until Quit.

    Installs SIGINT/SIGTERM handlers that stop the icon so the supervisor exits
    cleanly when the login session ends or systemd stops the service. If
    ``settings_url`` is given, an "Open settings" item opens it in the browser.
    If ``stop_event`` is a threading.Event, a background thread watches it and
    calls icon.stop() when set (allows the web endpoint to stop the tray).
    """
    import webbrowser

    import pystray

    def status_text(_item: Any) -> str:
        return f"SamWhispers: {supervisor.state.value}"

    def is_paused(_item: Any) -> bool:
        return supervisor.state == WorkerState.PAUSED

    def on_toggle_pause(icon: Any, _item: Any) -> None:
        if supervisor.state == WorkerState.PAUSED:
            supervisor.resume()
        else:
            supervisor.pause()
        icon.update_menu()

    def on_restart(_icon: Any, _item: Any) -> None:
        supervisor.restart()

    def on_restart_all(icon: Any, _item: Any) -> None:
        supervisor.request_relaunch()
        icon.stop()

    def on_open_settings(_icon: Any, _item: Any) -> None:
        if settings_url:
            webbrowser.open(settings_url)

    def on_quit(icon: Any, _item: Any) -> None:
        icon.stop()

    def update_ready(_item: Any) -> bool:
        return updater is not None and bool(updater.ready_version) and not supervisor.busy

    def on_update(_icon: Any, _item: Any) -> None:
        assert updater is not None
        try:
            updater.restart_to_update(restart_args or [])
        except Exception as exc:
            notify("SamWhispers", str(exc))

    items = [
        pystray.MenuItem(status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
    ]
    if settings_url:
        items.append(pystray.MenuItem("Open settings", on_open_settings, default=True))
    if updater is not None:
        items.append(
            pystray.MenuItem(
                lambda _item: f"Restart to update to {updater.ready_version}",
                on_update,
                visible=update_ready,
            )
        )
    items += [
        pystray.MenuItem("Pause", on_toggle_pause, checked=is_paused),
        pystray.MenuItem("Restart worker", on_restart),
        pystray.MenuItem("Restart SamWhispers", on_restart_all),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    ]
    menu = pystray.Menu(*items)

    icon = pystray.Icon(
        "samwhispers",
        icon=_make_image(supervisor.state),
        title="SamWhispers",
        menu=menu,
    )

    def on_state_change(state: WorkerState) -> None:
        def _update() -> None:
            icon.icon = _make_image(state)
            icon.title = f"SamWhispers ({state.value})"
            icon.update_menu()

        _on_tray_thread(_update)

    def refresh_menu() -> None:
        _on_tray_thread(icon.update_menu)

    def _on_tray_thread(change: Callable[[], None]) -> None:
        def _update() -> None:
            try:
                change()
            except Exception:
                log.debug("Failed to update tray icon", exc_info=True)

        if sys.platform == "linux":
            try:
                from gi.repository import GLib  # type: ignore[import-untyped]

                GLib.idle_add(_update)
                return
            except ImportError:
                pass
        if changes is not None:
            changes.put(_update)
        else:
            _update()

    # The plain X11 icon (no GTK) has no menu, only a click. It makes whoever changes
    # it wait for its own thread, forever if that one is stuck or gone. So it is
    # changed and stopped from a thread nobody waits for, and the app ends without it.
    changes: queue.Queue[Callable[[], None]] | None = None
    if sys.platform == "linux" and not pystray.Icon.HAS_MENU:
        changes = queue.Queue()

    def handle_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("Received signal %d, stopping tray", signum)
        if changes is not None and stop_event is not None:
            stop_event.set()
        else:
            icon.stop()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    supervisor.set_state_listener(on_state_change)
    supervisor.set_busy_listener(refresh_menu)
    if updater is not None:
        updater.on_change(refresh_menu)
    try:
        if changes is not None and stop_event is not None:
            _run_apart(icon, changes, stop_event)
            return
        if stop_event is not None:
            def _watch_stop() -> None:
                stop_event.wait()
                icon.stop()

            threading.Thread(target=_watch_stop, daemon=True, name="tray-stop-watcher").start()
        set_tray_icon(icon)
        icon.run()
    finally:
        set_tray_icon(None)
        supervisor.set_state_listener(None)
        supervisor.set_busy_listener(None)


def _receive_clicks(icon: Any) -> None:
    """Ask X11 for the clicks on the icon: pystray handles them but doesn't ask."""
    from Xlib import X  # type: ignore[import-untyped]

    icon._window.change_attributes(
        event_mask=X.ExposureMask | X.StructureNotifyMask | X.ButtonPressMask
    )


def _run_apart(icon: Any, changes: queue.Queue[Callable[[], None]], stop_event: Any) -> None:
    """Show the icon from other threads, until ``stop_event`` is set."""

    def apply_changes() -> None:
        while True:
            changes.get()()

    def show() -> None:
        try:
            _receive_clicks(icon)
        except Exception:
            log.warning("Clicks on the tray icon won't work", exc_info=True)
        try:
            icon.run()
        except Exception:
            log.warning("The tray icon stopped working", exc_info=True)

    threading.Thread(target=show, daemon=True, name="tray").start()
    threading.Thread(target=apply_changes, daemon=True, name="tray-changes").start()
    set_tray_icon(icon)
    stop_event.wait()
