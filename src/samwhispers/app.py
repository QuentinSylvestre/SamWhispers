"""Main application orchestration."""

from __future__ import annotations

import enum
import logging
import queue
import signal
import sys
import threading
import time
from types import FrameType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from samwhispers.postprocess import SnippetExpander

from samwhispers.audio import AudioRecorder, min_wav_size
from samwhispers.cleanup import CleanupProvider
from samwhispers.config import ACCENT_PROMPTS, BUILTIN_FILLERS, AppConfig, LANGUAGE_NAMES
from samwhispers.exceptions import ShutdownRequested
from samwhispers.history import HistoryStore
from samwhispers.livetext import LiveText
from samwhispers.overlay import OverlayController
from samwhispers.postprocess import TextPostprocessor
from samwhispers.server import WhisperServerManager
from samwhispers.transcribe import WhisperClient
from samwhispers.translate import Translator
from samwhispers.workersignals import BUSY_LINE, IDLE_LINE

log = logging.getLogger("samwhispers")

_EX_CONFIG = 78  # sysexits: configuration/startup failure — supervisor won't retry
_ACCENT_PROMPT_TEMPLATE = "The speaker has a {accent_name} accent."


def _dedup_words(words: list[str]) -> list[str]:
    """Deduplicate words case-insensitively while preserving order."""
    seen: set[str] = set()
    unique: list[str] = []
    for w in words:
        wl = w.lower()
        if wl not in seen:
            seen.add(wl)
            unique.append(w)
    return unique


class State(enum.Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"


class SamWhispers:
    """State-machine-driven voice-to-text daemon."""

    def __init__(self, config: AppConfig, manage_server: bool = True) -> None:
        self.config = config
        self._state = State.IDLE
        self._lock = threading.Lock()
        self._work_queue: queue.Queue[bytes] = queue.Queue()
        self._pending = 0  # recordings stopped but not yet fully processed
        self._recording_id = 0  # tells a recording from the one before it
        self._shutdown_event = threading.Event()
        self._supervised = not manage_server
        self._reported_busy = False

        self._languages = config.whisper.languages
        self._lang_index = 0

        self.overlay: OverlayController | None = (
            OverlayController() if config.overlay.enabled else None
        )

        self.recorder = AudioRecorder(
            sample_rate=config.audio.sample_rate,
            max_duration=config.audio.max_duration,
            keep_stream_open=config.audio.keep_stream_open,
            on_auto_stop=self._on_auto_stop,
            on_level=self._emit_level,
        )
        self.whisper = WhisperClient(
            server_url=config.whisper.server_url,
            language=self._languages[0],
            shutdown_event=self._shutdown_event,
        )
        self.cleanup = CleanupProvider(config.cleanup)
        self.translator = Translator(config.translation, config.cleanup)

        # Build filler word list from config
        filler_words: list[str] | None = None
        if config.filler.enabled:
            words = list(config.filler.words)
            for lang_words in BUILTIN_FILLERS.values():
                words.extend(lang_words)
            filler_words = _dedup_words(words)

        self.postprocessor = TextPostprocessor(
            config.postprocess,
            filler_words=filler_words,
        )

        # Snippet expander (trigger phrase -> expansion text)
        self._snippet_expander: SnippetExpander | None = None
        if config.snippets.enabled and config.snippets.items:
            from samwhispers.postprocess import SnippetExpander

            self._snippet_expander = SnippetExpander(config.snippets.items)

        self.whisper.prompt = self._build_prompt()
        self._live_text: LiveText | None = None

        self.history: HistoryStore | None = None
        if config.history.enabled:
            try:
                self.history = HistoryStore()
            except Exception:
                log.exception("Failed to open history store; history disabled")

        # When launched by the supervisor (manage_server=False), the supervisor
        # owns whisper-server and the worker only connects to it.
        self._server_manager: WhisperServerManager | None = None
        if config.whisper.managed and manage_server:
            self._server_manager = WhisperServerManager(config.whisper)

        # Language cycle params (only when multiple languages configured)
        lang_key = config.hotkey.language_key if len(self._languages) > 1 else None
        lang_cb = self._cycle_language if len(self._languages) > 1 else None

        # Select WSL or native backends -- typed as Any to allow either implementation
        self.injector: Any
        self.hotkey_listener: Any

        from samwhispers.wsl import is_wsl

        if is_wsl():
            log.info("WSL detected, using Windows interop for hotkeys and clipboard")
            from samwhispers.hotkeys import WSLHotkeyListener
            from samwhispers.inject import WSLTextInjector

            self.injector = WSLTextInjector(paste_delay=config.inject.paste_delay)
            self.hotkey_listener = WSLHotkeyListener(
                hotkey_str=config.hotkey.key,
                mode=config.hotkey.mode,
                on_start=self._on_record_start,
                on_stop=self._on_record_stop,
                language_key_str=lang_key,
                on_language_cycle=lang_cb,
            )
        else:
            from samwhispers.hotkeys import HotkeyListener
            from samwhispers.inject import TextInjector

            self.injector = TextInjector(paste_delay=config.inject.paste_delay)
            self.hotkey_listener = HotkeyListener(
                hotkey_str=config.hotkey.key,
                mode=config.hotkey.mode,
                on_start=self._on_record_start,
                on_stop=self._on_record_stop,
                language_key_str=lang_key,
                on_language_cycle=lang_cb,
            )

    def _build_prompt(self) -> str:
        """Build initial_prompt from vocabulary + accent config and current language."""
        parts: list[str] = []

        # --- Vocabulary portion ---
        words = list(self.config.vocabulary.words)
        lang = self.whisper.language
        # Bias recognition: add snippet triggers to vocabulary
        snippets = self.config.snippets
        if snippets.enabled and snippets.bias_recognition:
            words.extend(snippets.items.keys())
        if words:
            unique = _dedup_words(words)
            if len(unique) > 100:
                log.warning(
                    "Vocabulary has %d words; initial_prompt token limit is ~150-200 words. "
                    "Consider trimming the list.",
                    len(unique),
                )
            parts.append(", ".join(unique))

        # --- Accent portion ---
        accent = self.config.whisper.accent
        if accent and lang != accent:
            if self.config.whisper.accent_prompt.strip():
                parts.append(self.config.whisper.accent_prompt.strip())
            elif accent in ACCENT_PROMPTS:
                parts.append(ACCENT_PROMPTS[accent])
            else:
                accent_name = LANGUAGE_NAMES.get(accent, accent)
                parts.append(_ACCENT_PROMPT_TEMPLATE.format(accent_name=accent_name))

        return " ".join(parts)

    def run(self) -> None:
        """Start daemon: checks, worker thread, hotkey listener, block until shutdown."""
        self._startup_checks()

        if self.config.audio.keep_stream_open:
            self.recorder.warm()

        if self.overlay is not None:
            self.overlay.start()

        worker = threading.Thread(target=self._process_loop, daemon=True)
        worker.start()

        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        # On Windows, disable CTRL_C_EVENT at the OS level. This must come
        # AFTER signal.signal() which internally calls SetConsoleCtrlHandler.
        # The supervisor uses TerminateProcess for intentional stops.
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)

        self.hotkey_listener.start()
        log.info(
            "Ready. Listening for hotkey '%s' (mode=%s)...",
            self.config.hotkey.key,
            self.config.hotkey.mode,
        )
        # Use a polling loop instead of bare .wait() so that Ctrl+C
        # (SIGINT) is deliverable on Windows.  Event.wait(timeout) releases
        # the GIL and re-acquires it periodically, giving the interpreter a
        # chance to raise KeyboardInterrupt / run signal handlers.
        while not self._shutdown_event.wait(timeout=0.5):
            pass
        self.shutdown()

    def _handle_signal(self, signum: int, frame: FrameType | None) -> None:
        if sys.platform == "win32" and signum == signal.SIGINT:
            log.debug("Ignoring stray CTRL_C_EVENT (managed worker)")
            return
        log.info("Received signal %d, shutting down", signum)
        self._shutdown_event.set()

    def _cycle_language(self) -> None:
        """Cycle to the next language in the configured list."""
        with self._lock:
            if self._state != State.IDLE:
                log.debug("Busy (%s), ignoring language cycle", self._state.value)
                return
        self._lang_index = (self._lang_index + 1) % len(self._languages)
        lang = self._languages[self._lang_index]
        self.whisper.language = lang
        self.whisper.prompt = self._build_prompt()
        label = "Auto-detect" if lang == "auto" else lang
        log.info("Language switched to: %s", label)
        from samwhispers.notify import notify

        notify("SamWhispers", f"Language: {label}")

    def _emit_level(self, level: float) -> None:
        if self.overlay is not None:
            self.overlay.set_level(level)

    def _set_overlay(self, state: str) -> None:
        if self.overlay is not None:
            self.overlay.set_state(state)

    def _on_record_start(self) -> None:
        with self._lock:
            # A new recording may start while earlier ones are transcribed (they
            # queue up).
            busy = self._state == State.RECORDING
            if not busy:
                self._state = State.RECORDING
                self._recording_id += 1
            recording_id = self._recording_id
        if busy:
            log.warning("Already recording, ignoring hotkey")
            return
        self._report_busy()
        try:
            self.recorder.start()
        except Exception:
            log.exception("Failed to start recording (no audio device?)")
            with self._lock:
                self._state = State.PROCESSING if self._pending else State.IDLE
            self._report_busy()
            self.hotkey_listener.reset_toggle()
            return
        # The key is released on another thread, possibly before we get here.
        with self._lock:
            if not self._is_current(recording_id):
                if self._state != State.RECORDING:
                    self.recorder.stop()  # the release may have come before start()
                return
            self._set_overlay("recording")
        self._start_live_text(recording_id)
        log.info("Recording...")

    def _is_current(self, recording_id: int) -> bool:
        """Whether that recording is still under way. Call with the lock held."""
        return self._state == State.RECORDING and self._recording_id == recording_id

    def _start_live_text(self, recording_id: int) -> None:
        if self.overlay is None or not self.config.overlay.live_text:
            return
        overlay = self.overlay
        overlay.set_preview("")
        client = WhisperClient(self.config.whisper.server_url, self.whisper.language)
        client.prompt = self.whisper.prompt
        live = LiveText(
            self.recorder,
            client,
            show=lambda text: overlay.set_preview(self.postprocessor.normalize(text)),
            sample_rate=self.config.audio.sample_rate,
            busy=lambda: self._pending > 0,
        )
        with self._lock:
            if self._is_current(recording_id):
                self._live_text = live
                live.start()
                return
        live.stop()  # already released: nobody else would stop it

    def _stop_live_text(self) -> None:
        with self._lock:
            live, self._live_text = self._live_text, None
        if live is not None:
            live.stop()

    def _on_record_stop(self) -> None:
        with self._lock:
            if self._state != State.RECORDING:
                return
            self._state = State.PROCESSING
            self._pending += 1
        self._stop_live_text()
        self._set_overlay("processing")
        try:
            wav_bytes = self.recorder.stop()
        except Exception:
            log.exception("Failed to stop recording")
            self._finish_job()
            return
        self._work_queue.put(wav_bytes)

    def _finish_job(self) -> None:
        """One queued recording is done; go idle unless more work is under way."""
        with self._lock:
            self._pending = max(0, self._pending - 1)
            idle = self._state == State.PROCESSING and self._pending == 0
            if idle:
                self._state = State.IDLE
                self._set_overlay("idle")
        self._report_busy()

    def _report_busy(self) -> None:
        """Tell the supervisor whether a dictation is under way.

        It must not offer to restart the app for an update meanwhile. Sent on
        stderr, the one channel between the two.
        """
        if not self._supervised:
            return
        with self._lock:
            busy = self._state != State.IDLE or self._pending > 0
            if busy != self._reported_busy and sys.stderr is not None:
                self._reported_busy = busy
                # In one piece, so that no log line of another thread gets in between
                sys.stderr.write((BUSY_LINE if busy else IDLE_LINE) + "\n")
                sys.stderr.flush()

    def _on_auto_stop(self, wav_bytes: bytes) -> None:
        """Handle the max-duration auto-stop by processing the recorded audio.

        The recorder has already handed over the audio, so it is processed even
        if the hotkey was released while the recorder was stopping.
        """
        with self._lock:
            if self._state in (State.RECORDING, State.IDLE):
                self._state = State.PROCESSING
            self._pending += 1
        self._stop_live_text()
        self.hotkey_listener.reset_toggle()
        self._set_overlay("processing")
        from samwhispers.notify import notify

        notify("SamWhispers", "Recording stopped (max duration reached)")
        log.info("Auto-stop triggered, processing recorded audio")
        self._work_queue.put(wav_bytes)

    def _process_loop(self) -> None:
        """Worker thread: dequeue WAV bytes, transcribe, cleanup, inject."""
        while not self._shutdown_event.is_set():
            try:
                wav_bytes = self._work_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process_recording(wav_bytes)
            except ShutdownRequested:
                log.info("Processing interrupted by shutdown")
            except Exception:
                log.exception("Pipeline error")
            finally:
                self._finish_job()

    def _wait_for_paste_window(self) -> None:
        """In hold mode, wait until the hotkey is up before pasting.

        Otherwise a recording started meanwhile would turn Ctrl+V into e.g.
        Ctrl+Shift+Alt+V.
        """
        if self.config.hotkey.mode != "hold":
            return
        while not self._shutdown_event.is_set():
            with self._lock:
                if self._state != State.RECORDING:
                    break
            time.sleep(0.02)
        self.hotkey_listener.wait_released()

    def _process_recording(self, wav_bytes: bytes) -> None:
        min_size = min_wav_size(self.config.audio.sample_rate)
        if len(wav_bytes) < min_size:
            log.warning(
                "Recording too short (%d bytes, min=%d), skipping", len(wav_bytes), min_size
            )
            return

        # Estimate recording duration from WAV size: (size - 44 header) / (sample_rate * 2 bytes)
        duration = (len(wav_bytes) - 44) / (self.config.audio.sample_rate * 2)
        log.info("Transcribing (%.1fs, %d bytes)...", duration, len(wav_bytes))

        t0 = time.monotonic()
        text = self.whisper.transcribe(wav_bytes)
        transcribe_ms = (time.monotonic() - t0) * 1000
        log.info("Transcription took %.0fms", transcribe_ms)

        if not text.strip():
            log.warning("Empty transcription, skipping")
            return

        text = self.postprocessor.normalize(text)

        if self._snippet_expander:
            text = self._snippet_expander.expand(text)

        t0 = time.monotonic()
        text = self.cleanup.cleanup(text)
        cleanup_ms = (time.monotonic() - t0) * 1000
        if self.config.cleanup.enabled:
            log.info("Cleanup took %.0fms", cleanup_ms)

        # Optional translation: the original (post-cleanup) text is kept for
        # history; the translation is what gets injected.
        translated: str | None = None
        inject_source = text
        if self.config.translation.enabled:
            t0 = time.monotonic()
            translated = self.translator.translate(text)
            log.info("Translation took %.0fms", (time.monotonic() - t0) * 1000)
            inject_source = translated

        final = self.postprocessor.finalize(inject_source)

        # Dictated text stays out of the default log, which is kept on disk.
        log.info("Result: %d characters", len(final))
        log.debug("Result text: %s", final)

        if self.history is not None:
            try:
                self.history.add(
                    text,
                    language=self.whisper.language,
                    duration_ms=int(duration * 1000),
                    cleanup_used=self.config.cleanup.enabled,
                    translated_text=translated,
                )
            except Exception:
                log.exception("Failed to write transcription history")

        self._wait_for_paste_window()
        self.hotkey_listener.suppress()
        try:
            self.injector.inject(final)
        finally:
            self.hotkey_listener.resume()
        log.info(
            "Done (total pipeline: transcribe=%.0fms, cleanup=%.0fms)", transcribe_ms, cleanup_ms
        )

    def _startup_checks(self) -> None:
        """Validate mic, clipboard, whisper-server before entering main loop."""
        log.info("Running startup checks...")

        # Check audio device
        try:
            import sounddevice as sd  # type: ignore[import-untyped]

            sd.check_input_settings(samplerate=self.config.audio.sample_rate, channels=1)
            log.info("Audio device: OK")
        except Exception as e:
            log.warning("Audio device check failed: %s. Recording may not work.", e)

        # Start or check whisper-server
        if self._server_manager:
            try:
                self._server_manager.start()
                log.info("Whisper server (managed): OK")
            except (RuntimeError, TimeoutError, OSError) as e:
                log.error("Failed to start managed whisper-server: %s", e)
                raise SystemExit(_EX_CONFIG) from e
        elif self.whisper.health_check():
            log.info("Whisper server: OK")
        else:
            log.error(
                "Whisper server at %s is not reachable. Start the server and try again.",
                self.config.whisper.server_url,
            )
            raise SystemExit(_EX_CONFIG)

        # Check clipboard
        if self.injector.check_clipboard_available():
            log.info("Clipboard: OK")
        else:
            log.warning(
                "Clipboard not available. Text injection will fail. "
                "Install xclip (Linux) or check your display server."
            )

        # Check notifications
        from samwhispers.notify import check_notify_available

        if check_notify_available():
            log.info("Notifications: OK")
        else:
            log.warning(
                "Desktop notifications not available. "
                "Install notify-send (Linux) for language switch notifications."
            )

        # Log language configuration
        lang = self._languages[0]
        label = "Auto-detect" if lang == "auto" else lang
        if len(self._languages) > 1:
            log.info(
                "Language: %s (cycle with '%s' through %s)",
                label,
                self.config.hotkey.language_key,
                self._languages,
            )
            from samwhispers.notify import notify

            notify("SamWhispers", f"Language: {label}")
        else:
            log.info("Language: %s", label)

        # Vocabulary logging
        if self.config.vocabulary.words:
            log.info("Vocabulary: %d words", len(self.config.vocabulary.words))

        # Accent logging
        if self.config.whisper.accent:
            accent_name = LANGUAGE_NAMES.get(self.config.whisper.accent, self.config.whisper.accent)
            if self.config.whisper.accent_prompt:
                log.info("Accent bias: %s (custom prompt)", accent_name)
            else:
                log.info("Accent bias: %s (generic prompt)", accent_name)

        # Validate combined prompt token budget
        prompt = self._build_prompt()
        if prompt:
            # whisper.cpp initial_prompt limit: whisper_n_text_ctx()/2 ~ 224 tokens
            # Heuristic: ~4 chars per BPE token for English text
            estimated_tokens = len(prompt) / 4
            if estimated_tokens > 224:
                log.error(
                    "Combined prompt is too long (~%d tokens, limit ~224). "
                    "Reduce vocabulary list or accent_prompt. Prompt: %.100s...",
                    int(estimated_tokens),
                    prompt,
                )
                raise SystemExit(_EX_CONFIG)
            elif estimated_tokens > 180:
                log.warning(
                    "Combined prompt is approaching token limit (~%d/224 tokens). "
                    "Consider reducing vocabulary list or accent_prompt.",
                    int(estimated_tokens),
                )
            log.info(
                "Prompt (%d chars, ~%d tokens): %s",
                len(prompt),
                int(estimated_tokens),
                prompt,
            )

        # Filler logging
        if self.config.filler.enabled:
            log.info(
                "Filler removal: enabled (%d words of your own)", len(self.config.filler.words)
            )
        else:
            log.info("Filler removal: disabled")

        log.info("Startup checks complete")

    def shutdown(self) -> None:
        """Stop all components, close resources."""
        log.info("Shutting down...")
        self._shutdown_event.set()
        self._stop_live_text()
        self.hotkey_listener.stop()
        self.recorder.close()
        if self._server_manager:
            self._server_manager.stop()
        self.whisper.close()
        self.cleanup.close()
        self.translator.close()
        if self.overlay is not None:
            self.overlay.stop()
        log.info("Shutdown complete")
