"""Supervisor process: owns the tray icon, whisper-server, and a worker child.

The worker is the existing daemon (``python -m samwhispers``), spawned as a
subprocess. The supervisor keeps it alive, restarts it on crash, and exposes
pause/resume/restart controls for the tray icon and the web UI. Running the
worker as a child means a config-save restart can swap the worker without
tearing down the tray or the web server that serve the UI.

The supervisor also owns the managed whisper-server (instead of the worker), so
restarting the worker for an unrelated config change (hotkey, vocabulary,
cleanup, ...) does not reload the whisper model. The worker is always launched
with ``--unmanaged-server`` and simply connects to the server the supervisor
manages (or an external one when ``whisper.managed = false``).
"""

from __future__ import annotations

import collections
import enum
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from samwhispers.server import WhisperServerManager
    from samwhispers.webserver import WebServerHandle

from samwhispers import __version__, launch, updates
from samwhispers.childjob import tie_to_parent
from samwhispers.engine import BUILT_IN, NVIDIA
from samwhispers.notify import notify
from samwhispers.overlay import OverlayController
from samwhispers.ports import free_port
from samwhispers.workersignals import BUSY_LINE, IDLE_LINE

log = logging.getLogger("samwhispers.supervisor")
# Lines printed by the worker, already formatted by its own logging.
_worker_log = logging.getLogger("samwhispers.worker_output")

# Module-level storage for launch args (populated in main()) so relaunch() can access them.
_launch_args: dict[str, Any] = {}

_SHUTDOWN_GRACE = 5.0
_MAX_RESTARTS = 5
_RESTART_BACKOFF = 2.0
_POLL_INTERVAL = 1.0
_EX_CONFIG = 78  # sysexits: startup/config failure — don't retry
_CREATE_NO_WINDOW = 0x08000000  # Windows: run a console child without a window
_CREATE_NEW_PROCESS_GROUP = 0x00000200  # Windows: new process group (no parent Ctrl+C)


class WorkerState(enum.Enum):
    """Coarse worker lifecycle state surfaced to the tray icon."""

    STOPPED = "stopped"
    STARTING = "starting"  # spawned, not yet confirmed healthy
    RUNNING = "running"
    PAUSED = "paused"
    SETUP = "setup needed"  # fresh install: no speech model yet


class WorkerSupervisor:
    """Spawn, monitor, and restart the SamWhispers worker subprocess."""

    def __init__(
        self,
        config_path: str | None = None,
        verbose: bool = False,
        on_state_change: Callable[[WorkerState], None] | None = None,
    ) -> None:
        self._config_path = config_path
        self._verbose = verbose
        self._on_state_change = on_state_change

        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.RLock()
        self._monitor_thread: threading.Thread | None = None
        self._stop_event = threading.Event()  # set => supervisor is shutting down
        self._paused = False
        self._state = WorkerState.STOPPED

        # Log ring buffer (shared between worker stderr and supervisor logger)
        self._log_buffer: collections.deque[str] = collections.deque(maxlen=200)
        self._log_lock = threading.Lock()
        self._log_reader: threading.Thread | None = None

        # Capture supervisor logger output into the ring buffer
        handler = _RingBufferHandler(self._log_buffer, self._log_lock)
        logging.getLogger("samwhispers.supervisor").addHandler(handler)

        # Managed whisper-server is owned here, not by the worker.
        self._whisper_manager: WhisperServerManager | None = None
        self._whisper_lock = threading.Lock()

        # Startup ticks counter for STARTING→RUNNING transition
        self._startup_ticks = 0

        # Startup overlay: shown during launch, dismissed once worker is running.
        self._startup_overlay: OverlayController | None = None

        # Supervisor lifecycle events (checked by main() after tray/headless loop exits)
        self._shutdown_requested = threading.Event()
        self._relaunch_requested = threading.Event()

        # Address of the settings page, for notifications
        self.settings_url = "http://127.0.0.1:7891/"
        self.page_works = True
        self._worker_busy = False
        self._on_busy_change: Callable[[], None] | None = None
        # Where the managed whisper-server listens, if not where the config says
        self._server_url: str | None = None
        # Why the NVIDIA engine is not in use although it was chosen
        self.engine_problem: str | None = None
        self._starting_manager: WhisperServerManager | None = None
        self._cancel_start = threading.Event()
        # A model or engine is being downloaded: don't close the app for an update
        self.downloading = False

    # --- public API -----------------------------------------------------

    @property
    def state(self) -> WorkerState:
        with self._lock:
            return self._state

    @property
    def busy(self) -> bool:
        """Whether a dictation is being recorded or transcribed."""
        return self._worker_busy

    @property
    def uses_gpu(self) -> bool:
        manager = self._whisper_manager
        return manager is not None and manager.uses_gpu

    @property
    def logs(self) -> list[str]:
        with self._log_lock:
            return list(self._log_buffer)

    def set_state_listener(self, callback: Callable[[WorkerState], None] | None) -> None:
        """Register a callback invoked on every state transition (e.g. tray update)."""
        with self._lock:
            self._on_state_change = callback

    def start(self) -> None:
        """Start whisper-server (if managed), then the worker and monitor thread."""
        if self.needs_setup():
            log.info("No speech model yet: waiting for the welcome page")
            with self._lock:
                self._set_state(WorkerState.SETUP)
            return
        with self._lock:
            if not self._paused:
                self._set_state(WorkerState.STARTING)
        self._start_startup_overlay()
        self._start_whisper()
        with self._lock:
            if self._stop_event.is_set():
                return
            running = self._proc is not None and self._proc.poll() is None
            if not running and not self._paused:  # else the page was quicker
                self._terminate_proc()
                self._spawn()
        if self._monitor_thread is None or not self._monitor_thread.is_alive():
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop, daemon=True, name="supervisor-monitor"
            )
            self._monitor_thread.start()

    def start_in_background(self) -> None:
        """Start without waiting: loading a large model takes a while."""

        def run() -> None:
            try:
                self.start()
            except Exception:
                log.exception("SamWhispers failed to start")

        threading.Thread(target=run, daemon=True, name="supervisor-start").start()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    def needs_setup(self) -> bool:
        if not launch.is_installed():
            return False
        whisper = self._load_whisper_config()
        return (
            whisper is not None and whisper.managed and not Path(whisper.model_path).is_file()
        )

    def restart(self) -> None:
        """Restart the worker child (used after a config save needing a reload)."""
        if self.state == WorkerState.SETUP:
            if not self.needs_setup():  # a model was chosen some other way
                self.start_in_background()
            return
        log.info("Restarting worker...")
        with self._lock:
            self._terminate_proc()
            self._startup_ticks = 0
            if not self._paused and not self._stop_event.is_set():
                self._spawn()

    def restart_whisper(self) -> None:
        """Stop and restart the managed whisper-server, reloading whisper config."""
        log.info("Restarting managed whisper-server...")
        self._stop_whisper()
        self._start_whisper()

    def apply_config_change(self, restart_whisper: bool) -> None:
        """Apply a saved config change: bounce whisper-server only if needed.

        Whisper-server is reloaded only when ``[whisper]`` settings changed
        (the slow part -- model reload); the worker is always restarted to pick
        up the new config.
        """
        if restart_whisper:
            self.restart_whisper()
        self.restart()

    def pause(self) -> None:
        """Stop the worker so it releases the hotkey/mic, without exiting the supervisor."""
        with self._lock:
            if self._paused or self._state == WorkerState.SETUP:
                return
            self._paused = True
            self._terminate_proc()
            self._set_state(WorkerState.PAUSED)
        log.info("Worker paused")

    def resume(self) -> None:
        """Restart the worker after a pause."""
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._startup_ticks = 0
            if not self._stop_event.is_set():
                self._spawn()
        log.info("Worker resumed")

    def shutdown(self) -> None:
        """Stop the worker, whisper-server, and the monitor; the supervisor exits."""
        self._stop_event.set()
        starting = self._starting_manager
        if starting is not None:
            starting.stop()  # don't wait for a model that is still loading
        if self._startup_overlay is not None:
            self._startup_overlay.stop()
            self._startup_overlay = None
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3.0)
            if self._monitor_thread.is_alive():
                log.warning("Monitor thread did not exit within 3s (will be cleaned up at process exit)")
        with self._lock:
            self._terminate_proc()
            self._set_state(WorkerState.STOPPED)
        self._stop_whisper()
        log.info("Supervisor shutdown complete")

    def request_shutdown(self) -> None:
        """Signal the main thread to shut down after the tray/headless loop exits."""
        self._shutdown_requested.set()

    def request_relaunch(self) -> None:
        """Signal the main thread to re-exec after the tray/headless loop exits."""
        self._relaunch_requested.set()

    # --- internals ------------------------------------------------------

    def _build_cmd(self) -> list[str]:
        # The supervisor owns the managed whisper-server, so the worker always
        # runs unmanaged and just connects to it.
        cmd = launch.worker_command("--unmanaged-server")
        if self._config_path:
            cmd += ["--config", self._config_path]
        if self._server_url:
            cmd += ["--server-url", self._server_url]
        if self._verbose:
            cmd.append("--verbose")
        return cmd

    def _start_startup_overlay(self) -> None:
        """Show spinner overlay immediately so the user sees launch feedback."""
        try:
            from samwhispers.webconfig import current_app_config

            if not current_app_config(self._config_path).overlay.enabled:
                return
        except Exception:
            return
        ov = OverlayController()
        ov.start()
        ov.set_state("processing")
        self._startup_overlay = ov

    def _dismiss_startup_overlay(self) -> None:
        """Transition startup overlay to checkmark then dismiss after 1s."""
        ov = self._startup_overlay
        if ov is None:
            return
        self._startup_overlay = None
        ov.set_state("ready")
        threading.Timer(1.0, ov.stop).start()

    def _start_whisper(self) -> None:
        """Start the managed whisper-server if ``whisper.managed`` is set."""
        with self._whisper_lock:
            if self._stop_event.is_set() or self._whisper_manager is not None:
                return
            whisper_cfg = self._load_whisper_config()
            self._server_url = None
            self.engine_problem = None
            if whisper_cfg is None or not whisper_cfg.managed:
                return
            try:
                whisper_cfg = self._with_free_port(whisper_cfg)
                if whisper_cfg.server_bin == NVIDIA:
                    self._whisper_manager = self._start_nvidia_engine(whisper_cfg)
                if self._whisper_manager is None:
                    if whisper_cfg.server_bin == NVIDIA:
                        whisper_cfg = replace(whisper_cfg, server_bin=BUILT_IN)
                    self._whisper_manager = self._start_engine(whisper_cfg)
                log.info("Managed whisper-server started")
            except Exception:
                if self._start_cancelled():
                    return
                log.exception(
                    "Failed to start managed whisper-server; "
                    "the worker may be unable to transcribe until this is fixed"
                )
                notify(
                    "SamWhispers",
                    "Voice transcription unavailable \u2014 the speech engine failed to start",
                )

    def _with_free_port(self, whisper_cfg: Any) -> Any:
        """Move whisper-server to another port if something else has its own."""
        url = urlsplit(whisper_cfg.server_url)
        if url.hostname not in ("127.0.0.1", "localhost"):
            return whisper_cfg
        wanted = url.port or 8080
        port = free_port(wanted)
        if port == wanted:
            return whisper_cfg
        log.warning("Port %d is in use; the speech engine uses %d instead", wanted, port)
        self._server_url = f"{url.scheme}://{url.hostname}:{port}"
        return replace(whisper_cfg, server_url=self._server_url)

    def _start_engine(self, whisper_cfg: Any) -> WhisperServerManager:
        from samwhispers.server import WhisperServerManager

        manager = WhisperServerManager(whisper_cfg)
        self._starting_manager = manager
        try:
            if self._start_cancelled():
                raise RuntimeError("Another start or a stop was asked for")
            manager.start()
        except BaseException:
            manager.stop()
            raise
        finally:
            self._starting_manager = None
        return manager

    def _start_nvidia_engine(self, whisper_cfg: Any) -> WhisperServerManager | None:
        """Start the NVIDIA engine, or return None if the card isn't really used."""
        try:
            manager = self._start_engine(whisper_cfg)
        except Exception:
            if self._start_cancelled():
                raise
            log.exception("The NVIDIA engine failed to start")
        else:
            deadline = time.monotonic() + 2.0  # its messages may still be on their way
            while not manager.uses_gpu and time.monotonic() < deadline:
                time.sleep(0.05)
            if manager.uses_gpu:
                return manager
            manager.stop()
        self.engine_problem = "The NVIDIA card could not be used, so the processor is used instead."
        log.warning("%s", self.engine_problem)
        notify("SamWhispers", self.engine_problem)
        return None

    def _start_cancelled(self) -> bool:
        return self._stop_event.is_set() or self._cancel_start.is_set()

    def _stop_whisper(self) -> None:
        # Don't wait for a model that is still loading: it is no longer wanted
        self._cancel_start.set()
        starting = self._starting_manager
        if starting is not None:
            starting.stop()
        with self._whisper_lock:
            self._cancel_start.clear()
            manager, self._whisper_manager = self._whisper_manager, None
        if manager is not None:
            manager.stop()

    def _load_whisper_config(self) -> Any:
        """Load whisper config from disk without strict validation, or None on error."""
        try:
            from samwhispers.webconfig import current_app_config

            return current_app_config(self._config_path).whisper
        except Exception:
            log.exception("Failed to load config for whisper-server")
            return None

    def _spawn(self) -> None:
        """Launch a fresh worker process. Caller holds the lock."""
        self._set_busy(False)
        cmd = self._build_cmd()
        log.info("Starting worker: %s", " ".join(cmd))
        flags = (_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP) if sys.platform == "win32" else 0
        si = None
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
        self._proc = subprocess.Popen(cmd, creationflags=flags, stderr=subprocess.PIPE, text=True, startupinfo=si)
        tie_to_parent(self._proc)
        with self._log_lock:
            self._log_buffer.append("--- worker started ---")
        self._log_reader = threading.Thread(
            target=self._read_worker_logs, args=(self._proc,), daemon=True, name="worker-log-reader"
        )
        self._log_reader.start()
        self._set_state(WorkerState.STARTING)

    def _terminate_proc(self) -> None:
        """Terminate the current worker if running. Caller holds the lock."""
        proc, self._proc = self._proc, None
        reader, self._log_reader = self._log_reader, None
        if proc and proc.poll() is None:
            log.info("Stopping worker (pid %d)...", proc.pid)
            proc.terminate()
            try:
                proc.wait(timeout=_SHUTDOWN_GRACE)
            except subprocess.TimeoutExpired:
                log.warning("Worker did not exit gracefully, killing")
                proc.kill()
                proc.wait()
        if reader is not None:
            reader.join(timeout=2.0)
        self._set_busy(False)

    def _read_worker_logs(self, proc: subprocess.Popen[str]) -> None:
        """Read lines from worker stderr and append to the ring buffer.

        Must not take the lock: whoever stops the worker holds it, and waits for us.
        """
        if proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.rstrip("\n")
            if line in (BUSY_LINE, IDLE_LINE):
                if self._proc is proc:  # else it is being stopped
                    self._set_busy(line == BUSY_LINE)
            elif line:
                with self._log_lock:
                    self._log_buffer.append(line)
                _worker_log.info("%s", line)
        if self._proc is proc:
            self._set_busy(False)  # it has exited

    def set_busy_listener(self, callback: Callable[[], None] | None) -> None:
        self._on_busy_change = callback

    def _set_busy(self, busy: bool) -> None:
        if busy == self._worker_busy:
            return
        self._worker_busy = busy
        callback = self._on_busy_change
        if callback is not None:
            try:
                callback()
            except Exception:
                log.exception("Busy-change callback failed")

    def _set_state(self, state: WorkerState) -> None:
        """Update state and notify the listener. Caller holds the lock."""
        if state == self._state:
            return
        self._state = state
        if state == WorkerState.RUNNING:
            self._dismiss_startup_overlay()
        if (
            state in (WorkerState.RUNNING, WorkerState.SETUP)
            and self.page_works
            and launch.is_installed()
        ):
            updates.mark_started()
        callback = self._on_state_change
        if callback is not None:
            try:
                callback(state)
            except Exception:
                log.exception("State-change callback failed")

    def _monitor_loop(self) -> None:
        """Watch the worker; auto-restart on unexpected exit with capped backoff."""
        restart_count = 0
        while not self._stop_event.wait(timeout=_POLL_INTERVAL):
            with self._lock:
                proc = self._proc
                if self._paused or proc is None:
                    restart_count = 0
                    continue
            if proc.poll() is None:
                if self._state == WorkerState.STARTING:
                    self._startup_ticks += 1
                    if self._startup_ticks >= 3:
                        with self._lock:
                            self._set_state(WorkerState.RUNNING)
                restart_count = 0
                continue

            # Worker exited unexpectedly -- reap it and decide whether to restart.
            if self._log_reader is not None:
                self._log_reader.join(timeout=2.0)
            proc.wait()
            code = proc.returncode
            log.warning("Worker exited with code %d (restart #%d)", code, restart_count + 1)
            with self._log_lock:
                self._log_buffer.append(f"Worker exited with code {code} (restart #{restart_count + 1})")

            # Startup/config failure — deterministic, don't retry.
            if code == _EX_CONFIG:
                log.error(
                    "Worker startup failed (configuration or setup error). Not retrying."
                )
                notify(
                    "SamWhispers",
                    "SamWhispers couldn\u2019t start \u2014 click to open Logs",
                    on_click_url=f"{self.settings_url}#logs",
                )
                with self._lock:
                    if self._proc is proc:
                        self._set_state(WorkerState.STOPPED)
                return

            restart_count += 1
            if restart_count > _MAX_RESTARTS:
                log.critical(
                    "Worker has crashed %d times; giving up. SamWhispers is not running.",
                    restart_count - 1,
                )
                notify(
                    "SamWhispers",
                    "SamWhispers stopped after repeated failures \u2014 click to open Logs",
                    on_click_url=f"{self.settings_url}#logs",
                )
                with self._lock:
                    if self._proc is proc:
                        self._set_state(WorkerState.STOPPED)
                return
            log.error(
                "Worker crashed (exit code %s), restarting (attempt %d/%d)...",
                code,
                restart_count,
                _MAX_RESTARTS,
            )
            if self._stop_event.wait(timeout=min(_RESTART_BACKOFF * restart_count, 10.0)):
                return
            with self._lock:
                # Skip if an intentional pause/restart/shutdown replaced the process
                # while we were backing off.
                if self._stop_event.is_set() or self._paused or self._proc is not proc:
                    continue
                self._startup_ticks = 0
                self._spawn()


class _RingBufferHandler(logging.Handler):
    """Logging handler that appends formatted records to a shared ring buffer."""

    def __init__(self, buffer: collections.deque[str], lock: threading.Lock) -> None:
        super().__init__()
        self._buffer = buffer
        self._buf_lock = lock

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self._buf_lock:
                self._buffer.append(msg)
        except Exception:
            self.handleError(record)


class _LogFormatter(logging.Formatter):
    """Normal log lines, except worker output which is passed through as is."""

    def format(self, record: logging.LogRecord) -> str:
        if record.name == _worker_log.name:
            return record.getMessage()
        return super().format(record)


def log_file_path() -> Path:
    from samwhispers.history import resolve_data_dir

    return resolve_data_dir() / "samwhispers.log"


def _setup_logging(verbose: bool) -> None:
    """Log to a file (kept across restarts) and to the terminal if there is one.

    At login SamWhispers runs under pythonw, where ``sys.stderr`` is None, so
    the file is the only trace of a failed start.
    """
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    try:
        path = log_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            logging.handlers.RotatingFileHandler(
                path, maxBytes=1_000_000, backupCount=1, encoding="utf-8"
            )
        )
    except OSError as exc:
        if sys.stderr is not None:
            print(f"Could not open the log file: {exc}", file=sys.stderr)
    formatter = _LogFormatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s", datefmt="%m-%d %H:%M:%S"
    )
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers)


def _launch_argv(args: Any = None) -> list[str]:
    """Command-line arguments to start the supervisor again as it was started.

    Uses ``args`` (argparse namespace) when called from the detach path, or
    falls back to the module-level ``_launch_args`` dict for re-exec.
    """
    # Normalize to a dict
    if args is not None and not isinstance(args, dict):
        la = {
            "config": args.config,
            "verbose": args.verbose,
            "no_tray": args.no_tray,
            "no_web": args.no_web,
            "web_port": args.web_port,
        }
    elif args is not None:
        la = args
    else:
        la = _launch_args

    extra_args = ["--foreground"]
    if la.get("config"):
        extra_args += ["--config", la["config"]]
    if la.get("verbose"):
        extra_args.append("--verbose")
    if la.get("no_tray"):
        extra_args.append("--no-tray")
    if la.get("no_web"):
        extra_args.append("--no-web")
    if la.get("web_port") is not None:
        extra_args += ["--web-port", str(la["web_port"])]
    return extra_args


def _relaunch_detached(args: Any = None) -> None:
    """Start the supervisor as a detached background process, then return."""
    launch.spawn_background(launch.supervisor_command(*_launch_argv(args)))
    print("SamWhispers started in the background. Quit it from the tray icon.")
    print("Run with --foreground (-f) to keep it attached to this terminal.")


def main() -> None:
    """Entry point: supervise the worker and (optionally) show a tray icon."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="samwhispers-supervisor",
        description="Run SamWhispers in the background with a system tray icon.",
    )
    parser.add_argument("-c", "--config", help="Path to config.toml", default=None)
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Run headless without a tray icon (block until terminated)",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help="Do not start the config web UI",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=None,
        help="Port for the config web UI (default 7891)",
    )
    parser.add_argument(
        "-f",
        "--foreground",
        action="store_true",
        help="Run in this terminal instead of detaching to the background",
    )
    args = parser.parse_args()

    from samwhispers.singleinstance import is_running

    if is_running():
        if args.foreground:
            # Logging is not configured at this point, and pythonw has no stderr
            if sys.stderr is not None:
                print("Another SamWhispers instance is already running; exiting.", file=sys.stderr)
            return
        print("SamWhispers is already running.")
        if not args.no_web:
            _open_page(_running_settings_url(args.web_port))
        return

    # By default, detach to the background so the terminal is freed and closing
    # it doesn't kill SamWhispers. --foreground keeps it attached (and is what
    # the autostart service uses, since it manages the process itself). The
    # installed app has no terminal to free.
    if not args.foreground and not launch.is_installed():
        _relaunch_detached(args)
        return

    _setup_logging(args.verbose)

    from samwhispers.singleinstance import InstanceLock

    lock = InstanceLock()
    if not lock.acquire():
        log.error("Another SamWhispers instance is already running; exiting.")
        return

    # Store launch args for re-exec and write PID file
    global _launch_args
    _launch_args = {
        "config": args.config,
        "verbose": args.verbose,
        "no_tray": args.no_tray,
        "no_web": args.no_web,
        "web_port": args.web_port,
    }
    from samwhispers.singleinstance import delete_pid, write_pid

    write_pid()

    kind = "installed" if launch.is_installed() else "source copy"
    log.info("SamWhispers %s (%s)", __version__, kind)
    if launch.is_installed() and not args.config:
        from samwhispers.config import write_installed_config

        write_installed_config()

    supervisor = WorkerSupervisor(config_path=args.config, verbose=args.verbose)

    # Shared stop mechanism: the web endpoints call this to unblock the main thread.
    _main_stop = threading.Event()

    def _stop_main_loop() -> None:
        _main_stop.set()

    def _quit_app() -> None:
        supervisor.request_shutdown()
        _stop_main_loop()

    def _announce_update(version: str) -> None:
        threading.Thread(target=_say_update, args=(version,), daemon=True).start()

    def _say_update(version: str) -> None:
        while supervisor.busy:  # not in the middle of a dictation
            time.sleep(0.5)
        # Notifications can't be clicked on Windows, so say where to go
        notify(
            "SamWhispers",
            f"Version {version} is ready. To install it now, choose \u201cRestart to update\u201d "
            "in the tray menu or on the settings page. Otherwise it installs at the next start.",
        )

    updater = updates.Updater(
        lambda: supervisor.busy or supervisor.downloading, _quit_app, _announce_update
    )

    from samwhispers.webserver import DEFAULT_PORT

    # A port given on the command line is used as is, or not at all
    effective_port = args.web_port or free_port(DEFAULT_PORT)
    if not args.web_port and effective_port != DEFAULT_PORT:
        log.warning(
            "Port %d is in use; the settings page uses %d instead", DEFAULT_PORT, effective_port
        )
    web_handle = _start_web(
        supervisor, args.config, args.no_web, effective_port,
        stop_callback=_stop_main_loop, updater=updater,
    )

    # Wait for uvicorn to confirm the bind before advertising the port.
    # serve() returns a handle immediately; the actual bind happens in a daemon thread.
    # Check is_ready first (success path), then thread liveness (failure path).
    # Shut down the handle before nulling it so no threads are orphaned.
    if web_handle is not None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if web_handle.is_ready:
                break
            if not web_handle.thread.is_alive():
                log.warning(
                    "Web server thread died before binding on port %d; disabling web UI",
                    effective_port,
                )
                web_handle.shutdown()
                web_handle = None
                break
            time.sleep(0.05)
        else:
            # Deadline reached with thread still alive but port not bound.
            log.warning(
                "Web server did not confirm bind on port %d within 5s; disabling web UI",
                effective_port,
            )
            web_handle.shutdown()
            web_handle = None

    settings_url = web_handle.url if web_handle else None
    if settings_url:
        supervisor.settings_url = settings_url
        log.info("Config UI available at %s", settings_url)
    elif not args.no_web:
        supervisor.page_works = False
        notify(
            "SamWhispers",
            f"The settings page could not open: port {effective_port} is used by another program.",
        )

    # Write runtime metadata now that web topology and CSRF token are known
    from samwhispers.runtime import RuntimeMetadata, write_metadata

    csrf_token = web_handle.csrf_token if web_handle else None
    meta = RuntimeMetadata(
        pid=os.getpid(),
        web_enabled=not args.no_web and web_handle is not None,
        web_host="127.0.0.1",
        web_port=effective_port if not args.no_web and web_handle else None,
        config_path=str(args.config) if args.config else None,
        launch_args=sys.argv[:],
        executable=sys.executable,
        cwd=os.getcwd(),
        created_at=time.time(),
        csrf_token=csrf_token,
    )
    try:
        write_metadata(meta)
    except Exception:
        log.warning("Failed to write runtime metadata; CLI lifecycle may be limited")

    # After the page and before the tray: neither has to wait for the model to load
    supervisor.start_in_background()
    updater.start()
    if supervisor.needs_setup() and settings_url:
        if args.foreground:  # started at login or after an update
            notify("SamWhispers", "Open the settings from the tray icon to finish setup.")
        else:
            _open_page(settings_url)

    use_tray = not args.no_tray
    if use_tray:
        from samwhispers.tray import tray_available

        if not tray_available():
            log.warning(
                "pystray/Pillow not available; running headless. "
                "Install with 'pip install pystray Pillow' for a tray icon."
            )
            use_tray = False

    try:
        if use_tray:
            from samwhispers.tray import run_tray

            try:
                run_tray(
                    supervisor, settings_url, stop_event=_main_stop, updater=updater,
                    restart_args=_launch_argv(_launch_args),
                )
            except Exception:
                log.exception("Tray failed to start; falling back to headless mode")
                use_tray = False

        if not use_tray:
            # Headless: block until a termination signal or stop_callback fires.
            def _handle_signal(signum: int, frame: FrameType | None) -> None:
                log.info("Received signal %d, shutting down", signum)
                _main_stop.set()

            signal.signal(signal.SIGTERM, _handle_signal)
            signal.signal(signal.SIGINT, _handle_signal)
            while not _main_stop.wait(timeout=0.5):
                pass
    finally:
        supervisor.shutdown()
        if web_handle is not None:
            web_handle.shutdown()
        from samwhispers.runtime import delete_metadata

        delete_metadata()
        delete_pid()
        lock.release()

    if launch.is_installed():
        updates.mark_started()  # closed normally

    # Post-loop: check if a relaunch was requested
    if supervisor._relaunch_requested.is_set():
        _relaunch_detached()


def _running_settings_url(port: int | None) -> str:
    """Address of the settings page of the copy that is running."""
    from samwhispers.runtime import read_metadata

    meta = read_metadata()
    return f"http://127.0.0.1:{(meta.web_port if meta else None) or port or 7891}/"


def _open_page(url: str) -> None:
    import webbrowser

    print(f"Opening {url} ...")
    try:
        webbrowser.open(url)
    except Exception:
        log.debug("Could not open the browser", exc_info=True)


def _start_web(
    supervisor: WorkerSupervisor,
    config_path: str | None,
    no_web: bool,
    port: int | None,
    stop_callback: Callable[[], None] | None = None,
    updater: updates.Updater | None = None,
) -> WebServerHandle | None:
    """Start the config web UI in a background thread, or return None."""
    if no_web:
        return None
    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
    except ImportError:
        log.warning(
            "FastAPI/uvicorn not available; config UI disabled. "
            "Install with 'pip install fastapi uvicorn' to enable it."
        )
        return None
    try:
        from samwhispers.webserver import DEFAULT_PORT, create_app, serve

        app = create_app(
            supervisor, config_path=config_path, stop_callback=stop_callback,
            updater=updater, restart_args=_launch_argv(_launch_args),
        )
        handle = serve(app, port=port or DEFAULT_PORT)
        return handle
    except Exception:
        log.exception("Failed to start config web UI")
        return None


if __name__ == "__main__":
    main()
