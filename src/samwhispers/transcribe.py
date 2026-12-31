"""Whisper server HTTP client."""

from __future__ import annotations

import contextlib
import logging
import re
import socket
import threading
import time
from typing import Any

import httpx

from samwhispers.exceptions import ShutdownRequested

log = logging.getLogger("samwhispers")

_RETRYABLE = (httpx.ConnectError, httpx.ConnectTimeout)


def _rejoin_split_words(text: str) -> str:
    """Undo line breaks whisper-server puts inside a word ("regard\\nent").

    Each output line keeps its leading space when it starts a new word, so a
    line starting without one continues the previous word (or its punctuation).
    """
    return re.sub(r"\n(?=\S)", "", text)


class WhisperClient:
    """POST audio to whisper-server's /inference endpoint."""

    def __init__(
        self, server_url: str, language: str = "auto", shutdown_event: threading.Event | None = None
    ) -> None:
        self._language = language
        self._prompt: str = ""
        self._shutdown_event = shutdown_event
        self._closed = False
        self._socket: socket.socket | None = None
        self._client = httpx.Client(
            base_url=server_url.rstrip("/"),
            # Loading the certificates takes up to a second; plain http needs none
            verify=server_url.lower().startswith("https:"),
            timeout=httpx.Timeout(connect=5.0, read=120.0, write=10.0, pool=5.0),
        )

    @property
    def language(self) -> str:
        return self._language

    @language.setter
    def language(self, value: str) -> None:
        self._language = value

    @property
    def prompt(self) -> str:
        return self._prompt

    @prompt.setter
    def prompt(self, value: str) -> None:
        self._prompt = value

    def transcribe(self, wav_bytes: bytes, retries: int = 1) -> str:
        """Send WAV audio to /inference and return transcription text."""
        return self._post_with_retry(wav_bytes, retries=retries, backoff=1.0)

    def _post_with_retry(self, wav_bytes: bytes, retries: int, backoff: float) -> str:
        last_exc: Exception | None = None
        for attempt in range(1 + retries):
            try:
                data: dict[str, str] = {
                    "temperature": "0.0",
                    "response_format": "json",
                    "language": self._language,
                }
                if self._prompt:
                    data["prompt"] = self._prompt

                resp = self._client.post(
                    "/inference",
                    files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                    data=data,
                    extensions={"trace": self._on_http_step},
                )
                if resp.status_code >= 500:
                    last_exc = httpx.HTTPStatusError(
                        f"Server error {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                    if attempt < retries:
                        log.warning(
                            "Whisper server %d, retrying in %.0fs", resp.status_code, backoff
                        )
                        self._interruptible_sleep(backoff)
                        continue
                    raise last_exc
                resp.raise_for_status()
                try:
                    result = resp.json()
                except ValueError as exc:
                    raise RuntimeError(
                        f"Whisper server returned non-JSON response (status {resp.status_code})"
                    ) from exc
                return _rejoin_split_words(str(result.get("text", "")).strip())
            except _RETRYABLE as exc:
                last_exc = exc
                if attempt < retries:
                    log.warning("Whisper server unreachable, retrying in %.0fs", backoff)
                    self._interruptible_sleep(backoff)
                    continue
        raise last_exc if last_exc else RuntimeError("Transcription failed")

    def _interruptible_sleep(self, seconds: float) -> None:
        """Sleep that can be interrupted by the shutdown event."""
        if self._shutdown_event is not None:
            if self._shutdown_event.wait(seconds):
                raise ShutdownRequested("Shutdown requested during retry")
        else:
            time.sleep(seconds)

    def health_check(self) -> bool:
        """GET / returns 200 when whisper-server is ready."""
        try:
            resp = self._client.get("/")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def _on_http_step(self, event: str, info: dict[str, Any]) -> None:
        """Keep the socket for close(), and send nothing after it.

        close() can't interrupt a pending connect.
        """
        if event.endswith(("connect_tcp.complete", "start_tls.complete")):
            self._socket = info["return_value"].get_extra_info("socket")
        if self._closed and event.endswith("send_request_headers.started"):
            raise RuntimeError("Client closed")

    def close(self) -> None:
        """Close, cancelling a request under way in another thread."""
        self._closed = True
        if self._socket is not None:
            # On Linux, closing alone does not end a read waiting in another thread
            with contextlib.suppress(OSError):
                self._socket.shutdown(socket.SHUT_RDWR)
        self._client.close()
