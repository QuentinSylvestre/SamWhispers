"""Tests for global hotkey listener."""

from __future__ import annotations

import sys
import time
from typing import Any

import pytest

from samwhispers.hotkeys import HotkeyListener, parse_hotkey


def test_parse_ctrl_shift_space() -> None:
    """Parse ctrl+shift+space into pynput keys."""
    from pynput.keyboard import Key  # type: ignore[import-untyped]

    keys = parse_hotkey("ctrl+shift+space")
    assert Key.ctrl_l in keys
    assert Key.shift_l in keys
    assert Key.space in keys
    assert len(keys) == 3


def test_parse_alt_r() -> None:
    """Parse alt+r into pynput keys."""
    from pynput.keyboard import Key, KeyCode  # type: ignore[import-untyped]

    keys = parse_hotkey("alt+r")
    assert Key.alt_l in keys
    assert KeyCode.from_char("r") in keys
    assert len(keys) == 2


def test_parse_ctrl_space() -> None:
    """Parse ctrl+space."""
    from pynput.keyboard import Key  # type: ignore[import-untyped]

    keys = parse_hotkey("ctrl+space")
    assert Key.ctrl_l in keys
    assert Key.space in keys


def test_parse_f5() -> None:
    """Parse single F-key."""
    from pynput.keyboard import Key  # type: ignore[import-untyped]

    keys = parse_hotkey("f5")
    assert Key.f5 in keys
    assert len(keys) == 1


def test_parse_unknown_key_raises() -> None:
    """Unknown key name raises ValueError."""
    with pytest.raises(ValueError, match="Unknown key"):
        parse_hotkey("ctrl+badkey")


def test_parse_case_insensitive() -> None:
    """Parsing is case-insensitive."""
    from pynput.keyboard import Key  # type: ignore[import-untyped]

    keys = parse_hotkey("Ctrl+Shift+Space")
    assert Key.ctrl_l in keys
    assert Key.shift_l in keys
    assert Key.space in keys


def test_parse_language_key() -> None:
    """Parse language cycle hotkey ctrl+shift+l."""
    from pynput.keyboard import Key, KeyCode  # type: ignore[import-untyped]

    keys = parse_hotkey("ctrl+shift+l")
    assert Key.ctrl_l in keys
    assert Key.shift_l in keys
    assert KeyCode.from_char("l") in keys
    assert len(keys) == 3


# ---------------------------------------------------------------------------
# Listener behaviour, driven with key events like the ones Windows sends
# ---------------------------------------------------------------------------


def _listener(
    key: str = "ctrl+shift+space", mode: str = "hold", lang: str | None = None
) -> tuple[HotkeyListener, list[str]]:
    events: list[str] = []
    listener = HotkeyListener(
        key,
        mode,
        on_start=lambda: events.append("start"),
        on_stop=lambda: events.append("stop"),
        language_key_str=lang,
        on_language_cycle=lambda: events.append("lang"),
    )
    return listener, events


def _keys(*names: str) -> list[Any]:
    from pynput.keyboard import Key  # type: ignore[import-untyped]

    return [getattr(Key, name) for name in names]


HOTKEY = ("ctrl_l", "shift_l", "space")


def _press(listener: HotkeyListener) -> None:
    for key in _keys(*HOTKEY):
        listener._on_press(key)
    time.sleep(0.1)  # let the debounce timer fire


def _release(listener: HotkeyListener) -> None:
    for key in _keys(*HOTKEY):
        listener._on_release(key)


@pytest.fixture
def _no_os_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ignore the real keyboard."""
    monkeypatch.setattr("samwhispers.hotkeys._os_key_down", lambda key: None)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows key decoding")
@pytest.mark.parametrize("char", ["\x0c", "L", None])
def test_letter_hotkey_matches_whatever_char_windows_reports(char: str | None) -> None:
    """With modifiers held, L arrives as a control char, a capital, or no char at all."""
    from pynput.keyboard import KeyCode  # type: ignore[import-untyped]

    listener, events = _listener(lang="ctrl+shift+l")
    for key in [*_keys("ctrl_l", "shift_l"), KeyCode(vk=0x4C, char=char)]:
        listener._on_press(key)
    assert events == ["lang"]


def test_toggle_starts_again_after_auto_stop() -> None:
    """After an automatic stop, the next press must start, not send a second stop."""
    listener, events = _listener(mode="toggle")
    _press(listener)
    _release(listener)
    listener.reset_toggle()  # what the app does on auto-stop
    _press(listener)
    assert events == ["start", "start"]


@pytest.mark.usefixtures("_no_os_keys")
def test_release_during_paste_still_stops_hold_recording() -> None:
    listener, events = _listener()
    _press(listener)
    listener.suppress()
    _release(listener)
    assert events == ["start"]
    listener.resume()
    assert events == ["start", "stop"]


@pytest.mark.usefixtures("_no_os_keys")
def test_press_during_paste_starts_once_paste_is_done() -> None:
    listener, events = _listener()
    listener.suppress()
    _press(listener)
    assert events == []
    listener.resume()
    time.sleep(0.1)
    assert events == ["start"]


@pytest.mark.usefixtures("_no_os_keys")
def test_own_paste_keystrokes_are_not_a_press() -> None:
    """The injected Ctrl of our Ctrl+V must not complete a hotkey."""
    listener, events = _listener()
    listener.suppress()
    ctrl, shift, space = _keys(*HOTKEY)
    listener._on_press(ctrl, True)
    listener._on_press(shift)
    listener._on_press(space)
    listener.resume()
    time.sleep(0.1)
    assert events == []


@pytest.mark.usefixtures("_no_os_keys")
def test_toggle_key_held_through_paste_does_not_restart() -> None:
    """Still holding the press that stopped a recording is not a new press."""
    listener, events = _listener(mode="toggle")
    _press(listener)
    _release(listener)
    _press(listener)
    assert events == ["start", "stop"]
    listener.suppress()
    for key in _keys(*HOTKEY):
        listener._on_press(key)  # auto-repeat
    listener.resume()
    time.sleep(0.1)
    assert events == ["start", "stop"]


def test_hotkey_injected_by_mouse_software_is_seen_during_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Injected events are skipped during paste, so the OS key state must count."""
    listener, events = _listener()
    listener.suppress()
    for key in _keys(*HOTKEY):
        listener._on_press(key, True)
    monkeypatch.setattr("samwhispers.hotkeys._os_key_down", lambda key: True)
    listener.resume()
    time.sleep(0.1)
    assert events == ["start"]
