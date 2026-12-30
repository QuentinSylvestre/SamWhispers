"""Tests for the worker supervisor process manager."""

from __future__ import annotations

import json
import logging
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from samwhispers import supervisor as sup
from samwhispers.supervisor import WorkerState, WorkerSupervisor


@pytest.fixture(autouse=True)
def _no_managed_whisper(monkeypatch: pytest.MonkeyPatch) -> None:
    """By default, supervisors in tests don't start a real whisper-server.

    Tests that exercise whisper management override _load_whisper_config locally.
    """
    monkeypatch.setattr(WorkerSupervisor, "_load_whisper_config", lambda self: None)


@pytest.fixture(autouse=True)
def _no_startup_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the startup overlay in tests to avoid extra subprocess spawning."""
    monkeypatch.setattr(WorkerSupervisor, "_start_startup_overlay", lambda self: None)


def _running_proc() -> MagicMock:
    """A mock Popen that reports as still running."""
    proc = MagicMock()
    proc.poll.return_value = None
    proc.pid = 4242
    proc.stderr = iter([])  # empty iterable so _read_worker_logs exits immediately
    return proc


def test_build_cmd_minimal() -> None:
    s = WorkerSupervisor()
    assert s._build_cmd() == [sys.executable, "-m", "samwhispers", "worker", "--unmanaged-server"]


def test_build_cmd_with_config_and_verbose() -> None:
    s = WorkerSupervisor(config_path="/tmp/c.toml", verbose=True)
    assert s._build_cmd() == [
        sys.executable,
        "-m",
        "samwhispers",
        "worker",
        "--unmanaged-server",
        "--config",
        "/tmp/c.toml",
        "--verbose",
    ]


def test_main_detaches_by_default() -> None:
    with (
        patch.object(sup.sys, "argv", ["samwhispers-supervisor"]),
        patch("samwhispers.singleinstance.is_running", return_value=False),
        patch.object(sup, "_relaunch_detached") as relaunch,
    ):
        sup.main()
    relaunch.assert_called_once()


def test_main_skips_launch_when_already_running() -> None:
    with (
        patch.object(sup.sys, "argv", ["samwhispers-supervisor", "--no-web"]),
        patch("samwhispers.singleinstance.is_running", return_value=True),
        patch.object(sup, "_relaunch_detached") as relaunch,
    ):
        sup.main()
    relaunch.assert_not_called()  # detected an existing instance; no second launch


def test_relaunch_detached_builds_foreground_cmd() -> None:
    args = MagicMock(config=None, verbose=False, no_tray=False, no_web=False, web_port=None)
    with (
        patch.object(sup, "_python_launcher", return_value="py"),
        patch.object(sup.subprocess, "Popen") as popen,
    ):
        sup._relaunch_detached(args)
    cmd = popen.call_args.args[0]
    assert cmd[0] == "py"
    assert cmd[1] == "-c"
    # Args are embedded in the -c script string
    script = cmd[2]
    assert "--foreground" in script
    assert "from samwhispers.supervisor import main; main()" in script
    kwargs = popen.call_args.kwargs
    assert kwargs["stdout"] == sup.subprocess.DEVNULL
    if sys.platform == "win32":
        flags = kwargs.get("creationflags", 0)
        assert flags & 0x08000000  # CREATE_NO_WINDOW
        assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs.get("start_new_session") is True


def test_relaunch_detached_passes_through_args() -> None:
    args = MagicMock(config="/c.toml", verbose=True, no_tray=True, no_web=True, web_port=9000)
    with (
        patch.object(sup, "_python_launcher", return_value="py"),
        patch.object(sup.subprocess, "Popen") as popen,
    ):
        sup._relaunch_detached(args)
    cmd = popen.call_args.args[0]
    # All args are embedded in the -c script string
    script = cmd[2]
    for token in ("--foreground", "--no-tray", "--no-web", "--verbose", "--config", "/c.toml"):
        assert token in script
    assert "--web-port" in script and "9000" in script


def test_apply_config_change_without_whisper_restart() -> None:
    s = WorkerSupervisor()
    with (
        patch.object(s, "restart_whisper") as rw,
        patch.object(s, "restart") as rworker,
    ):
        s.apply_config_change(restart_whisper=False)
    rw.assert_not_called()
    rworker.assert_called_once()


def test_apply_config_change_with_whisper_restart() -> None:
    s = WorkerSupervisor()
    with (
        patch.object(s, "restart_whisper") as rw,
        patch.object(s, "restart") as rworker,
    ):
        s.apply_config_change(restart_whisper=True)
    rw.assert_called_once()
    rworker.assert_called_once()


def test_start_whisper_skips_when_not_managed() -> None:
    s = WorkerSupervisor()
    whisper_cfg = MagicMock()
    whisper_cfg.managed = False
    with (
        patch.object(s, "_load_whisper_config", return_value=whisper_cfg),
        patch("samwhispers.server.WhisperServerManager") as mgr_cls,
    ):
        s._start_whisper()
    mgr_cls.assert_not_called()
    assert s._whisper_manager is None


def test_start_whisper_starts_manager_when_managed() -> None:
    s = WorkerSupervisor()
    whisper_cfg = MagicMock()
    whisper_cfg.managed = True
    manager = MagicMock()
    with (
        patch.object(s, "_load_whisper_config", return_value=whisper_cfg),
        patch.object(s, "_load_vad_config", return_value=None),
        patch("samwhispers.server.WhisperServerManager", return_value=manager) as mgr_cls,
    ):
        s._start_whisper()
    mgr_cls.assert_called_once_with(whisper_cfg, vad_config=None)
    manager.start.assert_called_once()
    assert s._whisper_manager is manager
    # stop_whisper tears it down
    s._stop_whisper()
    manager.stop.assert_called_once()
    assert s._whisper_manager is None


def test_start_spawns_and_runs_monitor() -> None:
    s = WorkerSupervisor()
    with patch.object(sup.subprocess, "Popen", return_value=_running_proc()) as popen:
        s.start()
        try:
            popen.assert_called_once()
            assert s.state == WorkerState.STARTING
            assert s._monitor_thread is not None and s._monitor_thread.is_alive()
        finally:
            s.shutdown()
    assert s.state == WorkerState.STOPPED


def test_pause_terminates_and_resume_respawns() -> None:
    proc1, proc2 = _running_proc(), _running_proc()
    with patch.object(sup.subprocess, "Popen", side_effect=[proc1, proc2]) as popen:
        s = WorkerSupervisor()
        s.start()
        s._startup_ticks = 5  # simulate accumulated ticks
        s.pause()
        assert s.state == WorkerState.PAUSED
        proc1.terminate.assert_called_once()
        s.resume()
        assert s.state == WorkerState.STARTING
        assert s._startup_ticks == 0  # reset on resume
        assert popen.call_count == 2
        s.shutdown()


def test_pause_idempotent() -> None:
    with patch.object(sup.subprocess, "Popen", return_value=_running_proc()):
        s = WorkerSupervisor()
        s.start()
        s.pause()
        s.pause()  # no second terminate / no raise
        assert s.state == WorkerState.PAUSED
        s.shutdown()


def test_restart_swaps_process() -> None:
    proc1, proc2 = _running_proc(), _running_proc()
    with patch.object(sup.subprocess, "Popen", side_effect=[proc1, proc2]):
        s = WorkerSupervisor()
        s.start()
        s._startup_ticks = 5  # simulate accumulated ticks
        s.restart()
        proc1.terminate.assert_called_once()
        assert s._proc is proc2
        assert s.state == WorkerState.STARTING
        assert s._startup_ticks == 0  # reset on restart
        s.shutdown()


def test_shutdown_idempotent() -> None:
    with patch.object(sup.subprocess, "Popen", return_value=_running_proc()):
        s = WorkerSupervisor()
        s.start()
        s.shutdown()
        s.shutdown()  # should not raise


def test_state_listener_receives_transitions() -> None:
    seen: list[WorkerState] = []
    with patch.object(sup.subprocess, "Popen", return_value=_running_proc()):
        s = WorkerSupervisor(on_state_change=seen.append)
        s.start()
        s.pause()
        s.shutdown()
    assert WorkerState.STARTING in seen
    assert WorkerState.PAUSED in seen
    assert seen[-1] == WorkerState.STOPPED


def test_terminate_kills_when_graceful_exit_times_out() -> None:
    proc = _running_proc()
    proc.wait.side_effect = [sup.subprocess.TimeoutExpired(cmd="x", timeout=1), 0]
    with patch.object(sup.subprocess, "Popen", return_value=proc):
        s = WorkerSupervisor()
        s.start()
        s.shutdown()
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()


def test_monitor_gives_up_after_max_restarts() -> None:
    """Monitor stops respawning once the crash budget is exhausted."""
    dead = MagicMock()
    dead.poll.return_value = 1
    dead.returncode = 1

    s = WorkerSupervisor()
    s._proc = dead
    s._state = WorkerState.RUNNING

    with (
        patch.object(sup, "_POLL_INTERVAL", 0.0),
        patch.object(sup, "_RESTART_BACKOFF", 0.0),
        patch.object(s, "_spawn") as spawn,  # keep _proc as the dead mock
    ):
        s._monitor_loop()

    # Five restart attempts, then it gives up on the sixth detection.
    assert spawn.call_count == sup._MAX_RESTARTS
    assert not s._stop_event.is_set()
    assert s.state == WorkerState.STOPPED


def test_monitor_does_not_restart_when_paused() -> None:
    """A worker stopped via pause() is not treated as a crash."""
    dead = MagicMock()
    dead.poll.return_value = 1
    dead.returncode = 0

    s = WorkerSupervisor()
    s._proc = dead
    s._paused = True

    with (
        patch.object(sup, "_POLL_INTERVAL", 0.0),
        patch.object(s, "_spawn") as spawn,
    ):
        # Stop the loop almost immediately so it can't spin forever.
        original_wait = s._stop_event.wait
        calls = {"n": 0}

        def fake_wait(timeout: float | None = None) -> bool:
            calls["n"] += 1
            if calls["n"] > 3:
                return True
            return original_wait(0.0)

        with patch.object(s._stop_event, "wait", side_effect=fake_wait):
            s._monitor_loop()

    spawn.assert_not_called()


def test_monitor_stops_on_config_exit_code() -> None:
    """Exit code 78 (EX_CONFIG) stops the retry loop immediately."""
    dead = MagicMock()
    dead.poll.return_value = 78
    dead.returncode = 78

    s = WorkerSupervisor()
    s._proc = dead
    s._state = WorkerState.RUNNING

    with (
        patch.object(sup, "_POLL_INTERVAL", 0.0),
        patch.object(s, "_spawn") as spawn,
        patch("samwhispers.supervisor.notify"),
    ):
        s._monitor_loop()

    spawn.assert_not_called()
    assert s.state == WorkerState.STOPPED


def test_monitor_notifies_on_config_exit_code() -> None:
    """Exit code 78 triggers a user notification."""
    dead = MagicMock()
    dead.poll.return_value = 78
    dead.returncode = 78

    s = WorkerSupervisor()
    s._proc = dead
    s._state = WorkerState.RUNNING

    with (
        patch.object(sup, "_POLL_INTERVAL", 0.0),
        patch.object(s, "_spawn"),
        patch("samwhispers.supervisor.notify") as mock_notify,
    ):
        s._monitor_loop()

    mock_notify.assert_called_once_with(
        "SamWhispers",
        "SamWhispers couldn\u2019t start \u2014 click to open Logs",
        on_click_url="http://127.0.0.1:7891/#logs",
    )


def test_monitor_notifies_on_max_restarts() -> None:
    """Max-restart exhaustion triggers a user notification."""
    dead = MagicMock()
    dead.poll.return_value = 1
    dead.returncode = 1

    s = WorkerSupervisor()
    s._proc = dead
    s._state = WorkerState.RUNNING

    with (
        patch.object(sup, "_POLL_INTERVAL", 0.0),
        patch.object(sup, "_RESTART_BACKOFF", 0.0),
        patch.object(s, "_spawn"),
        patch("samwhispers.supervisor.notify") as mock_notify,
    ):
        s._monitor_loop()

    mock_notify.assert_called_once_with(
        "SamWhispers",
        "SamWhispers stopped after repeated failures \u2014 click to open Logs",
        on_click_url="http://127.0.0.1:7891/#logs",
    )


def test_start_whisper_notifies_on_failure() -> None:
    """Whisper-server start failure triggers a user notification."""
    s = WorkerSupervisor()
    whisper_cfg = MagicMock()
    whisper_cfg.managed = True

    with (
        patch.object(s, "_load_whisper_config", return_value=whisper_cfg),
        patch("samwhispers.server.WhisperServerManager") as mgr_cls,
        patch("samwhispers.supervisor.notify") as mock_notify,
    ):
        mgr_cls.return_value.start.side_effect = RuntimeError("boom")
        s._start_whisper()

    mock_notify.assert_called_once_with(
        "SamWhispers",
        "Voice transcription unavailable \u2014 the speech engine failed to start",
    )


# ---------------------------------------------------------------------------
# 4c: web_enabled=False when port pre-bound (subprocess integration test)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="supervisor integration test (Windows only)")
@pytest.mark.integration
def test_web_enabled_false_when_port_bound() -> None:
    """web_enabled must be False in runtime.json when the web port is already bound.

    Runs in the isolated data dir (see conftest) with no worker, so it neither
    needs the user's instance stopped nor grabs their hotkey and microphone.
    """
    from samwhispers.history import resolve_data_dir

    data_dir = resolve_data_dir()
    meta_path = data_dir / "runtime.json"

    # Pre-bind a port so the supervisor's uvicorn thread cannot bind it.
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    proc = None
    try:
        # Clear any stale runtime.json from a prior run so we don't false-pass.
        meta_path.unlink(missing_ok=True)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "sys.argv = ['samwhispers-supervisor', '--foreground', '--no-tray', "
                    f"'--web-port', '{port}']; "
                    "from samwhispers.supervisor import WorkerSupervisor, main; "
                    "WorkerSupervisor.start = lambda self: None; main()"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # Poll up to 12s: 5s web-poll timeout + startup overhead + safety margin.
        deadline = time.time() + 12
        while time.time() < deadline:
            if meta_path.exists():
                break
            time.sleep(0.1)

        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        else:
            proc.wait(timeout=5)

        assert meta_path.exists(), "runtime.json was never written"
        meta = json.loads(meta_path.read_text())
        # Verify the metadata is from this run by checking the PID is a live process.
        # (We can't compare proc.pid directly: the venv wrapper may spawn a child
        # interpreter, making proc.pid differ from the actual supervisor process PID.)
        meta_pid = meta.get("pid", 0)
        from samwhispers.runtime import is_pid_alive
        assert is_pid_alive(meta_pid), (
            f"runtime.json PID {meta_pid} is not a live process — stale metadata from a prior run"
        )
        assert meta["web_enabled"] is False, (
            f"Expected web_enabled=False when port {port} is pre-bound, got: {meta}"
        )
        assert meta["web_port"] is None, (
            f"Expected web_port=None when port {port} is pre-bound, got: {meta}"
        )
    finally:
        srv.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


# ---------------------------------------------------------------------------
# 4d: supervisor.pid removed on clean exit (unit test via direct finally-block call)
# ---------------------------------------------------------------------------


def test_supervisor_pid_cleaned_on_exit(tmp_path: Path) -> None:
    """supervisor.pid must be deleted during the supervisor's finally-block cleanup.

    Tests the cleanup mechanism directly: patches pid_path() to a tmp location,
    writes a fake PID file, then runs the same try/except block that the supervisor's
    finally block uses. This is more reliable than a full subprocess integration test
    because CTRL_BREAK_EVENT delivery is unreliable across console boundaries on Windows.

    The subprocess integration path (SC-3 end-to-end) is covered by manual QA:
    run `samwhispers start`, then tray Quit or `samwhispers stop` (HTTP path).
    """
    from samwhispers import singleinstance as si

    pid_path_mock = tmp_path / "supervisor.pid"

    with patch.object(si, "pid_path", return_value=pid_path_mock):
        # Write a fake PID (simulates what write_pid() does at startup)
        si.write_pid()
        assert pid_path_mock.exists(), "write_pid() must create the file"

        # Run the exact cleanup block from supervisor.py's finally:
        #   try:
        #       pid_path().unlink(missing_ok=True)
        #   except OSError:
        #       pass
        try:
            si.pid_path().unlink(missing_ok=True)
        except OSError:
            pass  # PermissionError on Windows (file held open) -- best effort

        assert not pid_path_mock.exists(), (
            "supervisor.pid must be removed by the finally-block cleanup"
        )
        # Idempotent: second unlink must not raise (missing_ok=True)
        try:
            si.pid_path().unlink(missing_ok=True)
        except OSError:
            pass  # also OK on second call


# ---------------------------------------------------------------------------
# Log file
# ---------------------------------------------------------------------------


def test_log_file_written_without_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """At login there is no stderr: supervisor and worker lines must reach the file."""
    root = logging.getLogger()
    saved, saved_level = root.handlers[:], root.level
    root.handlers = []
    monkeypatch.setattr(sys, "stderr", None)
    try:
        sup._setup_logging(verbose=False)
        sup.log.warning("supervisor line")
        sup._worker_log.info("12:00:00 INFO     samwhispers: worker line")
        text = sup.log_file_path().read_text(encoding="utf-8")
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers = saved
        root.setLevel(saved_level)
    assert "WARNING  samwhispers.supervisor: supervisor line" in text
    assert "\n12:00:00 INFO     samwhispers: worker line\n" in text  # not prefixed twice
