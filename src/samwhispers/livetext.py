"""Live text in the overlay while speaking.

Display only: about once a second the recent audio is transcribed and shown.
What gets typed comes from the normal pass over the whole recording once it
ends, so nothing here can lose or change words.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from samwhispers.audio import AudioRecorder, min_wav_size, numpy_to_wav
from samwhispers.transcribe import WhisperClient

log = logging.getLogger("samwhispers")

_INTERVAL = 1.0  # pause between two refreshes, on top of the time one takes
_WINDOW_SECONDS = 30.0  # what Whisper handles in one go
_MAX_FAILURES = 3


class LiveText:
    """Refreshes the text of one recording until ``stop`` is called."""

    def __init__(
        self,
        recorder: AudioRecorder,
        client: WhisperClient,
        show: Callable[[str], None],
        sample_rate: int,
        busy: Callable[[], bool],
    ) -> None:
        self._recorder = recorder
        self._client = client  # owned by this object: closing it cancels a refresh
        self._show = show
        self._sample_rate = sample_rate
        self._busy = busy
        self._stop = threading.Event()
        self._lock = threading.Lock()  # no text is shown once stop() returned

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="live-text").start()

    def stop(self) -> None:
        """Stop at once. A refresh under way is dropped, so the final pass doesn't wait."""
        with self._lock:
            self._stop.set()
        self._client.close()

    def _loop(self) -> None:
        failures = 0
        while not self._stop.wait(_INTERVAL):
            if self._busy():
                continue  # an earlier recording is still being transcribed: it goes first
            try:
                self._refresh()
                failures = 0
            except Exception:
                if self._stop.is_set():
                    return
                failures += 1
                log.warning("Live text refresh failed", exc_info=True)
                if failures >= _MAX_FAILURES:
                    log.warning("No more live text for this recording")
                    return

    def _refresh(self) -> None:
        window = int(_WINDOW_SECONDS * self._sample_rate)
        audio = self._recorder.snapshot(max_samples=window)[-window:]
        wav = numpy_to_wav(audio, self._sample_rate)
        if len(wav) < min_wav_size(self._sample_rate):
            return
        text = self._client.transcribe(wav, retries=0)
        with self._lock:
            if text and not self._stop.is_set():
                self._show(text)
