"""Global hotkey listener with hold and toggle modes."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger("samwhispers")

# Mapping of common key names to pynput Key attributes
_SPECIAL_KEYS: dict[str, str] = {
    "ctrl": "ctrl_l",
    "ctrl_l": "ctrl_l",
    "ctrl_r": "ctrl_r",
    "shift": "shift_l",
    "shift_l": "shift_l",
    "shift_r": "shift_r",
    "alt": "alt_l",
    "alt_l": "alt_l",
    "alt_r": "alt_r",
    "space": "space",
    "tab": "tab",
    "enter": "enter",
    "esc": "esc",
    "escape": "esc",
    "backspace": "backspace",
    "delete": "delete",
    "home": "home",
    "end": "end",
    "f1": "f1",
    "f2": "f2",
    "f3": "f3",
    "f4": "f4",
    "f5": "f5",
    "f6": "f6",
    "f7": "f7",
    "f8": "f8",
    "f9": "f9",
    "f10": "f10",
    "f11": "f11",
    "f12": "f12",
}


def check_hotkey(hotkey_str: str) -> None:
    """Raise ValueError if any part of a hotkey string is not a known key."""
    for part in hotkey_str.lower().split("+"):
        part = part.strip()
        if part not in _SPECIAL_KEYS and len(part) != 1:
            raise ValueError(f"Unknown key: {part!r}")


def parse_hotkey(hotkey_str: str) -> set[Any]:
    """Parse a hotkey string like 'ctrl+shift+alt' into pynput key objects."""
    from pynput.keyboard import Key, KeyCode  # type: ignore[import-untyped]

    keys: set[Key | KeyCode] = set()
    for part in hotkey_str.lower().split("+"):
        part = part.strip()
        if part in _SPECIAL_KEYS:
            keys.add(getattr(Key, _SPECIAL_KEYS[part]))
        elif len(part) == 1:
            keys.add(KeyCode.from_char(part))
        else:
            raise ValueError(f"Unknown key: {part!r}")
    return keys


def _normalize_key(key: Any) -> Any:
    """Normalize a key event to match parsed hotkey keys.

    Maps ctrl_r -> ctrl_l, shift_r -> shift_l, alt_r -> alt_l so that
    either side of a modifier matches the hotkey definition.

    Letters and digits are matched by virtual-key code on Windows: while a
    modifier is held the reported char changes (ctrl+shift+l arrives as
    "\\x0c", ctrl+alt+r with no char at all).
    """
    from pynput.keyboard import Key, KeyCode

    if isinstance(key, KeyCode):
        vk = key.vk
        if sys.platform == "win32" and vk and (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A):
            return KeyCode.from_char(chr(vk).lower())
        if key.char:
            return KeyCode.from_char(key.char.lower())
        return key

    _ALIASES = {
        Key.ctrl_r: Key.ctrl_l,
        Key.shift_r: Key.shift_l,
        Key.alt_r: Key.alt_l,
    }
    return _ALIASES.get(key, key)


def _os_key_down(key: Any) -> bool | None:
    """Ask Windows whether a key is down right now; None if it can't be known.

    Also sees keys injected by mouse software, which can't be told apart from
    our own injected Ctrl+V in the event stream.
    """
    if sys.platform != "win32":
        return None
    import ctypes

    from pynput.keyboard import Key, KeyCode

    either_side = {Key.ctrl_l: 0x11, Key.shift_l: 0x10, Key.alt_l: 0x12}
    if key in either_side:
        vk = either_side[key]
    elif isinstance(key, KeyCode):
        if not (key.char and key.char.isascii() and key.char.isalnum()):
            return None
        vk = ord(key.char.upper())
    else:
        vk = key.value.vk
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


# Minimum hold duration (seconds) before hotkey activates.
# Filters phantom modifier events from OS/console operations.
_DEBOUNCE_SECONDS = 0.05


class HotkeyListener:
    """Detect push-to-talk hotkey in hold or toggle mode."""

    def __init__(
        self,
        hotkey_str: str,
        mode: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        language_key_str: str | None = None,
        on_language_cycle: Callable[[], None] | None = None,
    ) -> None:
        self._hotkey_keys = parse_hotkey(hotkey_str)
        self._mode = mode
        self._on_start = on_start
        self._on_stop = on_stop
        self._pressed: set[Any] = set()
        self._active = False  # Toggle state
        self._suppressed = False
        self._activated = False  # True after debounce confirms real press
        self._released_while_suppressed = False
        self._held_at_suppress = False
        self._lock = threading.Lock()
        self._listener: Any = None
        self._lang_keys: set[Any] | None = None
        self._on_language_cycle = on_language_cycle
        self._debounce_timer: threading.Timer | None = None
        if language_key_str and on_language_cycle:
            self._lang_keys = parse_hotkey(language_key_str)

    def start(self) -> None:
        """Start the hotkey listener (non-blocking daemon thread)."""
        from pynput.keyboard import Listener

        self._listener = Listener(on_press=self._on_press, on_release=self._on_release)
        self._listener.daemon = True
        self._listener.start()
        log.info("Hotkey listener started (mode=%s)", self._mode)

    def stop(self) -> None:
        """Stop the listener."""
        if self._listener:
            self._listener.stop()
            self._listener = None
        log.debug("Hotkey listener stopped")

    def suppress(self) -> None:
        """Stop triggering on hotkey events (during paste).

        Physical key changes are still tracked so that resume() can catch up
        on a hotkey pressed or released while the paste was in progress.
        """
        with self._lock:
            self._suppressed = True
            self._released_while_suppressed = False
            self._held_at_suppress = self._hotkey_keys.issubset(self._pressed)
            self._pressed.clear()

    def resume(self) -> None:
        """Resume hotkey detection after paste, acting on anything missed."""
        from pynput.keyboard import Key

        down = {key: _os_key_down(key) for key in self._hotkey_keys}
        with self._lock:
            self._suppressed = False
            self._pressed |= {key for key, is_down in down.items() if is_down}
            # Ctrl is not trusted here: our own Ctrl+V has just released it.
            released = self._released_while_suppressed or any(
                is_down is False for key, is_down in down.items() if key != Key.ctrl_l
            )
            missed_release = self._activated and released
            if missed_release:
                self._activated = False
            # Still holding the press that ended the last recording isn't a new press.
            missed_press = self._hotkey_keys.issubset(self._pressed) and (
                self._released_while_suppressed or not self._held_at_suppress
            )

        if self._mode == "hold" and missed_release:
            self._on_stop()
        elif missed_press and not self._activated:
            self._schedule_activation()

    def reset_toggle(self) -> None:
        """Forget toggle state: the app is no longer recording."""
        with self._lock:
            self._active = False

    def wait_released(self, timeout: float = 1.0) -> None:
        """Wait (bounded) until no hotkey key is held, so a paste isn't modified."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._hotkey_keys & self._pressed:
                    return
            time.sleep(0.01)

    def _on_press(self, key: Any, injected: Any = False) -> None:
        with self._lock:
            normalized = _normalize_key(key)
            if self._suppressed:
                if not injected:  # our own Ctrl+V is injected
                    self._pressed.add(normalized)
                return
            if normalized in self._pressed:
                return  # Filter key repeat
            self._pressed.add(normalized)

            lang_match = self._lang_keys is not None and self._lang_keys.issubset(self._pressed)
            hotkey_match = self._hotkey_keys.issubset(self._pressed)

        if lang_match and self._on_language_cycle:
            self._on_language_cycle()
        elif hotkey_match:
            self._schedule_activation()

    def _schedule_activation(self) -> None:
        """Start debounce timer. Fires on_start only if keys still held after delay."""
        with self._lock:
            if self._debounce_timer is not None:
                return  # Already scheduled
            self._debounce_timer = threading.Timer(_DEBOUNCE_SECONDS, self._confirm_activation)
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _confirm_activation(self) -> None:
        """Called after debounce delay. Activate only if hotkey keys are still held."""
        with self._lock:
            self._debounce_timer = None
            if self._suppressed:
                return
            if not self._hotkey_keys.issubset(self._pressed):
                return  # Keys released during debounce — phantom event
            self._activated = True

        if self._mode == "hold":
            self._on_start()
        else:  # toggle
            with self._lock:
                if self._active:
                    self._active = False
                    action = "stop"
                else:
                    self._active = True
                    action = "start"
            if action == "stop":
                self._on_stop()
            else:
                self._on_start()

    def _on_release(self, key: Any, injected: Any = False) -> None:
        with self._lock:
            normalized = _normalize_key(key)
            if self._suppressed:
                if not injected:
                    self._pressed.discard(normalized)
                    if normalized in self._hotkey_keys:
                        self._released_while_suppressed = True
                return
            self._pressed.discard(normalized)
            was_activated = self._activated
            if self._mode == "toggle" and normalized in self._hotkey_keys:
                self._activated = False
            # Cancel pending debounce if key released before it fires
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None

        if self._mode == "hold" and normalized in self._hotkey_keys and was_activated:
            with self._lock:
                self._activated = False
            self._on_stop()


# Windows Virtual Key codes for WSL hotkey listener
_VK_MAP: dict[str, int] = {
    "ctrl": 0xA2,  # VK_LCONTROL
    "ctrl_l": 0xA2,
    "ctrl_r": 0xA3,
    "shift": 0xA0,  # VK_LSHIFT
    "shift_l": 0xA0,
    "shift_r": 0xA1,
    "alt": 0xA4,  # VK_LMENU
    "alt_l": 0xA4,
    "alt_r": 0xA5,
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}


def parse_hotkey_vk(hotkey_str: str) -> list[int]:
    """Parse a hotkey string into Windows Virtual Key codes."""
    codes: list[int] = []
    for part in hotkey_str.lower().split("+"):
        part = part.strip()
        if part in _VK_MAP:
            codes.append(_VK_MAP[part])
        elif len(part) == 1:
            codes.append(ord(part.upper()))
        else:
            raise ValueError(f"Unknown key for WSL: {part!r}")
    return codes


class WSLHotkeyListener:
    """Detect push-to-talk hotkey on WSL via PowerShell GetAsyncKeyState polling."""

    def __init__(
        self,
        hotkey_str: str,
        mode: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        language_key_str: str | None = None,
        on_language_cycle: Callable[[], None] | None = None,
    ) -> None:
        self._vk_codes = parse_hotkey_vk(hotkey_str)
        self._mode = mode
        self._on_start = on_start
        self._on_stop = on_stop
        self._suppressed = False
        self._lock = threading.Lock()
        self._process: Any = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._active = False  # Recording was started by this listener
        self._lang_vk_codes: list[int] | None = None
        self._on_language_cycle = on_language_cycle
        if language_key_str and on_language_cycle:
            self._lang_vk_codes = parse_hotkey_vk(language_key_str)

    def start(self) -> None:
        """Start the PowerShell hotkey polling subprocess."""
        from samwhispers.wsl import find_windows_exe

        ps = find_windows_exe("powershell.exe")
        if not ps:
            raise RuntimeError("powershell.exe not found for WSL hotkey listener")

        # Build PowerShell script that polls GetAsyncKeyState
        vk_array = ",".join(f"0x{c:02X}" for c in self._vk_codes)

        # Language hotkey polling (optional)
        lang_section = ""
        if self._lang_vk_codes:
            lang_vk_array = ",".join(f"0x{c:02X}" for c in self._lang_vk_codes)
            lang_section = f"$langKeys = @({lang_vk_array})\n$langDown = $false\n"
            lang_loop = (
                "    $allLang = $true\n"
                "    foreach ($k in $langKeys) {\n"
                "        if (([KS]::GetAsyncKeyState($k) -band 0x8000) -eq 0) {\n"
                "            $allLang = $false; break\n"
                "        }\n"
                "    }\n"
                '    if ($allLang -and -not $langDown) { $langDown = $true; Write-Output "LANG"; [Console]::Out.Flush() }\n'
                "    elseif (-not $allLang -and $langDown) { $langDown = $false }\n"
            )
        else:
            lang_loop = ""

        script = (
            'Add-Type -TypeDefinition @"\n'
            "using System;\n"
            "using System.Runtime.InteropServices;\n"
            "public class KS {\n"
            '    [DllImport("user32.dll")]\n'
            "    public static extern short GetAsyncKeyState(int vKey);\n"
            "}\n"
            '"@\n'
            f"$keys = @({vk_array})\n"
            "$down = $false\n"
            f"{lang_section}"
            "while ($true) {\n"
            "    $all = $true\n"
            "    foreach ($k in $keys) {\n"
            "        if (([KS]::GetAsyncKeyState($k) -band 0x8000) -eq 0) {\n"
            "            $all = $false; break\n"
            "        }\n"
            "    }\n"
            '    if ($all -and -not $down) { $down = $true; Write-Output "PRESS"; [Console]::Out.Flush() }\n'
            '    elseif (-not $all -and $down) { $down = $false; Write-Output "RELEASE"; [Console]::Out.Flush() }\n'
            f"{lang_loop}"
            "    Start-Sleep -Milliseconds 15\n"
            "}\n"
        )

        self._running = True
        self._process = subprocess.Popen(
            [ps, "-NoProfile", "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()
        log.info("WSL hotkey listener started (mode=%s, polling via GetAsyncKeyState)", self._mode)

    def _read_loop(self) -> None:
        """Read PRESS/RELEASE/LANG events from PowerShell subprocess."""
        while self._running:
            proc = self._process
            if not proc or not proc.stdout:
                break
            line = proc.stdout.readline().strip()
            if not line:
                if proc.poll() is not None:
                    break
                continue

            with self._lock:
                # Never drop the release that ends a hold: it would leave the mic on.
                ends_hold = self._mode == "hold" and self._active and line == "RELEASE"
                if self._suppressed and not ends_hold:
                    continue

            if line == "LANG":
                if self._on_language_cycle:
                    self._on_language_cycle()
                continue

            if self._mode == "hold":
                if line == "PRESS":
                    self._active = True
                    self._on_start()
                elif line == "RELEASE":
                    self._active = False
                    self._on_stop()
            else:  # toggle
                if line == "PRESS":
                    if self._active:
                        self._active = False
                        self._on_stop()
                    else:
                        self._active = True
                        self._on_start()

    def stop(self) -> None:
        """Stop the listener."""
        self._running = False
        if self._process:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                log.warning("WSL hotkey process did not terminate within 5s, sending SIGKILL")
                self._process.kill()
                self._process.wait(timeout=10)
            self._process = None
        log.debug("WSL hotkey listener stopped")

    def reset_toggle(self) -> None:
        """Forget toggle state: the app is no longer recording."""
        if self._mode == "toggle":
            self._active = False

    def wait_released(self, timeout: float = 1.0) -> None:
        """No-op: the app already waits for the hold to end."""

    def suppress(self) -> None:
        with self._lock:
            self._suppressed = True

    def resume(self) -> None:
        with self._lock:
            self._suppressed = False
