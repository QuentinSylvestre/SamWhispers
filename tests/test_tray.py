"""Tests for the tray icon."""

from __future__ import annotations

import queue
import threading
from unittest.mock import MagicMock

from samwhispers import tray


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
