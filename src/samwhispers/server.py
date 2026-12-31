"""Managed whisper-server subprocess."""

from __future__ import annotations

import atexit
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from samwhispers.childjob import tie_to_parent
from samwhispers.config import WhisperConfig
from samwhispers.engine import BUILT_IN, named_engine
from samwhispers.model_manifest import VAD_ARTIFACT, verify_file
from samwhispers.transcribe import WhisperClient

log = logging.getLogger("samwhispers")

_READY_POLL_INTERVAL = 0.5
_READY_TIMEOUT = 90.0  # large models can take ~25s to load from a cold disk
_SHUTDOWN_GRACE = 5.0
_MAX_RESTARTS = 5
_RESTART_BACKOFF = 2.0
# What whisper-server prints when the model runs on an NVIDIA card. Finding a
# card or loading the CUDA library is not enough.
_GPU_IN_USE = re.compile(r"using CUDA\d+ backend")


def _resolve_server_bin(raw_path: str) -> str:
    """Resolve the whisper-server binary path, handling platform variants.

    On Windows, if the given path doesn't exist, look for it in Release/ next to
    it, where Visual Studio puts what it builds
    (build/bin/Release/whisper-server.exe), with .exe added if missing.
    """
    named = named_engine(raw_path)
    if named is not None:
        return str(named)
    p = Path(raw_path)
    if p.is_file():
        return str(p.resolve())
    if sys.platform == "win32":
        win_candidate = p.parent / "Release" / (p.name.removesuffix(".exe") + ".exe")
        if win_candidate.is_file():
            return str(win_candidate.resolve())
    return str(p.resolve())


def _find_silence_model(models_dir: Path) -> Path | None:
    """The silence-filter model next to the speech model, if it is usable.

    With it, whisper-server only decodes the parts that contain speech, so
    silence and background noise no longer turn into made-up sentences. It is
    optional: dictation must work without it, and a damaged file would make
    every request fail, hence the checksum.
    """
    path = models_dir / VAD_ARTIFACT.filename
    if not path.is_file():
        log.info(
            "Silence filter off: %s not found. Download it there from %s",
            path,
            VAD_ARTIFACT.url,
        )
        return None
    if not verify_file(path, VAD_ARTIFACT.sha256):
        log.warning("Silence filter off: %s is damaged. Delete it and download it again.", path)
        return None
    return path


class WhisperServerManager:
    """Spawn, monitor, and restart whisper-server."""

    def __init__(self, config: WhisperConfig) -> None:
        self._config = config
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._monitor_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.uses_gpu = False  # what the engine says, once it is ready

        parsed = urlparse(config.server_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = str(parsed.port or 8080)

        # Note: parsed.hostname preserves the original form ("localhost" vs
        # "127.0.0.1"). whisper-server treats both identically for binding,
        # so no normalization is applied. If this causes issues with specific
        # whisper-server versions, normalize to "127.0.0.1" here.

        if self._host not in ("127.0.0.1", "localhost", "::1"):
            log.warning(
                "whisper.server_url binds managed server to non-loopback host %r. "
                "The whisper-server API has no authentication -- "
                "ensure this is intentional.",
                self._host,
            )

        self._bin = _resolve_server_bin(config.server_bin)
        self._model = str(Path(config.model_path).resolve())
        self._silence_model = _find_silence_model(Path(self._model).parent)

        atexit.register(self.stop)

    def _build_cmd(self) -> list[str]:
        cmd = [
            self._bin, "-m", self._model, "--host", self._host, "--port", self._port,
            "-sns",
        ]
        if self._silence_model is not None:
            cmd.extend(["--vad", "-vm", str(self._silence_model)])
        return cmd

    def start(self) -> None:
        """Spawn whisper-server and block until it passes health check."""
        self._spawn()
        try:
            self._wait_ready()
        except RuntimeError:
            if self._silence_model is None or self._stop_event.is_set():
                raise
            # e.g. a whisper-server build from before it had the silence filter
            log.warning("whisper-server did not start; retrying without the silence filter")
            self._silence_model = None
            self._spawn()
            self._wait_ready()
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()

    def _spawn(self) -> None:
        cmd = self._build_cmd()
        log.info("Starting whisper-server: %s", " ".join(cmd))
        # On Windows, run the console binary without popping a window when the
        # parent has no console (e.g. launched via pythonw at login).
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        si = None
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
        self.uses_gpu = False
        env = None
        if sys.platform == "linux" and self._config.server_bin == BUILT_IN:
            # Its libraries sit next to it
            env = {**os.environ, "LD_LIBRARY_PATH": str(Path(self._bin).parent)}
        with self._lock:
            self._stderr_lines = []
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, startupinfo=si,
                env=env,
            )
            tie_to_parent(self._proc)
            self._stderr_thread = threading.Thread(
                target=self._read_stderr, daemon=True, name="whisper-stderr"
            )
            self._stderr_thread.start()

    def _read_stderr(self) -> None:
        """Read stderr from whisper-server, keeping last 50 lines for diagnostics."""
        with self._lock:
            proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw_line in proc.stderr:
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            if _GPU_IN_USE.search(line):
                self.uses_gpu = True
            self._stderr_lines = self._stderr_lines[-49:] + [line]

    @property
    def last_stderr(self) -> list[str]:
        """Last captured stderr lines from whisper-server (for diagnostics)."""
        return list(self._stderr_lines)

    def _wait_ready(self) -> None:
        client = WhisperClient(server_url=self._config.server_url)
        deadline = time.monotonic() + _READY_TIMEOUT
        try:
            while time.monotonic() < deadline:
                if self._stop_event.is_set():
                    raise RuntimeError("whisper-server was stopped while it was starting")
                with self._lock:
                    proc = self._proc
                if proc and proc.poll() is not None:
                    raise RuntimeError(
                        f"whisper-server exited immediately with code {proc.returncode}. "
                        f"Possible causes: binary/model path incorrect, port {self._port} "
                        "already in use, or unsupported hardware. "
                        "Run the binary manually to see full output."
                    )
                if client.health_check():
                    log.info("whisper-server is ready on port %s", self._port)
                    return
                time.sleep(_READY_POLL_INTERVAL)
        finally:
            client.close()
        raise TimeoutError(
            f"whisper-server not ready after {_READY_TIMEOUT}s. "
            "The model may be too large -- try a smaller one."
        )

    def _monitor_loop(self) -> None:
        restart_count = 0
        while not self._stop_event.is_set():
            with self._lock:
                proc = self._proc
            if proc and proc.poll() is not None:
                if self._stop_event.is_set():
                    return
                # Reap the crashed process to avoid zombies
                proc.wait()
                restart_count += 1
                if restart_count > _MAX_RESTARTS:
                    log.critical(
                        "whisper-server has crashed %d times; giving up. "
                        "Transcription will be unavailable.",
                        restart_count - 1,
                    )
                    return
                log.error(
                    "whisper-server crashed (exit code %d), restarting (attempt %d/%d)...",
                    proc.returncode,
                    restart_count,
                    _MAX_RESTARTS,
                )
                if self._stop_event.wait(timeout=min(_RESTART_BACKOFF * restart_count, 10.0)):
                    return
                try:
                    self._spawn()
                    self._wait_ready()
                    restart_count = 0
                    log.info("whisper-server recovered successfully")
                except Exception:
                    log.exception("Failed to restart whisper-server")
                    return
            self._stop_event.wait(timeout=1.0)

    def stop(self) -> None:
        """Terminate the managed server process."""
        atexit.unregister(self.stop)
        self._stop_event.set()
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3.0)
        with self._lock:
            proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            log.info("Stopping whisper-server (pid %d)...", proc.pid)
            proc.terminate()
            try:
                proc.wait(timeout=_SHUTDOWN_GRACE)
            except subprocess.TimeoutExpired:
                log.warning("whisper-server did not exit gracefully, killing")
                proc.kill()
                proc.wait()
