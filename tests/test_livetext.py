"""Tests for the live text shown while speaking."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from samwhispers.livetext import LiveText
from samwhispers.transcribe import WhisperClient

RATE = 16000


@pytest.fixture(autouse=True)
def fast_refresh() -> Iterator[None]:
    with patch("samwhispers.livetext._INTERVAL", 0.01):
        yield


def _live(
    client: MagicMock | WhisperClient,
    shown: list[str],
    seconds: float = 2.0,
    busy: Callable[[], bool] = lambda: False,
) -> LiveText:
    recorder = MagicMock()
    recorder.snapshot.return_value = np.zeros(int(seconds * RATE), dtype=np.float32)
    return LiveText(recorder, client, shown.append, RATE, busy)  # type: ignore[arg-type]


def _wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert condition()


def test_shows_text_until_stopped() -> None:
    client = MagicMock()
    client.transcribe.return_value = "hello"
    shown: list[str] = []
    live = _live(client, shown)
    live.start()
    _wait_for(lambda: len(shown) >= 2)
    live.stop()
    count = len(shown)
    time.sleep(0.05)
    assert len(shown) == count
    client.close.assert_called_once()


def test_sends_only_the_recent_audio() -> None:
    client = MagicMock()
    client.transcribe.return_value = "hello"
    shown: list[str] = []
    live = _live(client, shown, seconds=45)
    live._refresh()
    wav = client.transcribe.call_args.args[0]
    assert len(wav) == 44 + 30 * RATE * 2


def test_waits_while_an_earlier_recording_is_transcribed() -> None:
    client = MagicMock()
    client.transcribe.return_value = "hello"
    shown: list[str] = []
    busy = threading.Event()
    busy.set()
    live = _live(client, shown, busy=busy.is_set)
    live.start()
    time.sleep(0.05)
    client.transcribe.assert_not_called()
    busy.clear()
    _wait_for(lambda: bool(shown))
    live.stop()


@pytest.mark.parametrize("seconds,text", [(0.2, "hello"), (2.0, "")])
def test_keeps_the_previous_text_when_there_is_nothing_new(seconds: float, text: str) -> None:
    client = MagicMock()
    client.transcribe.return_value = text
    shown: list[str] = []
    _live(client, shown, seconds=seconds)._refresh()
    assert shown == []


def test_gives_up_after_repeated_failures() -> None:
    client = MagicMock()
    client.transcribe.side_effect = RuntimeError("server gone")
    live = _live(client, [])
    live._loop()  # returns by itself
    assert client.transcribe.call_count == 3


def test_stop_drops_a_refresh_under_way() -> None:
    """The server only abandons the work once it sees the connection close."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(5)
    client = WhisperClient(f"http://127.0.0.1:{server.getsockname()[1]}")
    shown: list[str] = []
    live = _live(client, shown)
    live.start()
    conn, _ = server.accept()
    conn.settimeout(5)
    received = 0
    while received < 2 * RATE * 2:  # the whole recording has been sent
        received += len(conn.recv(65536))
    live.stop()
    started = time.monotonic()
    while conn.recv(65536):  # b"" once the client hung up
        pass
    assert time.monotonic() - started < 1
    _wait_for(lambda: not any(t.name == "live-text" for t in threading.enumerate()))
    conn.close()
    server.close()
    assert shown == []


def test_stop_while_connecting_sends_nothing() -> None:
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(5)
    connecting, go_on = threading.Event(), threading.Event()
    connect = socket.create_connection

    def slow_connect(*args: object, **kwargs: object) -> socket.socket:
        connecting.set()
        go_on.wait(5)
        return connect(*args, **kwargs)  # type: ignore[arg-type]

    live = _live(WhisperClient(f"http://127.0.0.1:{server.getsockname()[1]}"), [])
    with patch("socket.create_connection", slow_connect):
        live.start()
        assert connecting.wait(5)
        live.stop()
        go_on.set()
        conn, _ = server.accept()
        conn.settimeout(5)
        assert conn.recv(65536) == b""
    conn.close()
    server.close()
