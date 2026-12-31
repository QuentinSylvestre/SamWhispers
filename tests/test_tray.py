"""Tests for the tray icon."""

from __future__ import annotations

import queue
import sys
import threading
from unittest.mock import MagicMock

import pytest

from samwhispers import tray
from samwhispers.supervisor import WorkerState


def test_a_stuck_x11_icon_does_not_keep_the_app_from_closing() -> None:
    stuck = threading.Event()  # never set
    icon = MagicMock()
    icon.run.side_effect = stuck.wait
    changes: queue.Queue = queue.Queue()
    changes.put(stuck.wait)
    stop = threading.Event()
    app = threading.Thread(target=tray._run_apart, args=(icon, changes, stop), daemon=True)
    app.start()
    stop.set()
    app.join(5)
    assert not app.is_alive()


@pytest.mark.skipif(sys.platform != "linux", reason="plain X11 icon")
def test_plain_x11_icon_receives_clicks() -> None:
    from Xlib import X
    from Xlib.error import DisplayError

    try:
        from pystray import _xorg
    except DisplayError:
        pytest.skip("no display")
    icon = _xorg.Icon("test", icon=tray._make_image(WorkerState.RUNNING))
    tray._receive_clicks(icon)
    assert icon._window.get_attributes().your_event_mask & X.ButtonPressMask
