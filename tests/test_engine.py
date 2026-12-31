"""Tests for the engines of the installed app."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from samwhispers import engine, supervisor
from samwhispers.config import WhisperConfig
from samwhispers.server import WhisperServerManager, _resolve_server_bin
from samwhispers.supervisor import WorkerSupervisor


def test_built_in_engine_follows_the_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for folder in ("one", "two"):  # e.g. an AppImage, mounted elsewhere each time
        monkeypatch.setattr(engine.launch, "bundle_dir", lambda folder=folder: tmp_path / folder)
        assert Path(_resolve_server_bin("built-in")).parent == tmp_path / folder / "engine"


def test_older_nvidia_engine_is_used_until_the_new_one_is_there() -> None:
    old, new = engine.nvidia_engine("b1"), engine.nvidia_engine()
    for path, expected in ((old, old), (new, new)):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        assert engine.installed_nvidia_engine() == expected


@pytest.mark.parametrize(
    ("line", "used"),
    [
        ("whisper_backend_init_gpu: using CUDA0 backend", True),
        ("ggml_cuda_init: found 1 CUDA devices (Total VRAM: 8187 MiB):", False),
        ("whisper_backend_init_gpu: no GPU found", False),
    ],
)
def test_gpu_counts_as_used_only_when_the_model_runs_on_it(line: str, used: bool) -> None:
    manager = WhisperServerManager(WhisperConfig())
    manager._proc = MagicMock(stderr=[line.encode()])
    manager._read_stderr()
    assert manager.uses_gpu is used


def test_nvidia_engine_that_does_not_use_the_card_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    class Engine:
        uses_gpu = False

        def __init__(self, config: WhisperConfig) -> None:
            self.config = config

        def start(self) -> None:
            started.append(self.config.server_bin)

        def stop(self) -> None:
            started.append("stop")

    s = WorkerSupervisor()
    monkeypatch.setattr(s, "_load_whisper_config", lambda: WhisperConfig(server_bin="nvidia"))
    monkeypatch.setattr("samwhispers.server.WhisperServerManager", Engine)
    monkeypatch.setattr(supervisor, "free_port", lambda port: port)
    with patch.object(supervisor, "notify") as told:
        s._start_whisper()
    assert started == ["nvidia", "stop", "built-in"]
    assert s.engine_problem and told.called


def test_engine_moves_to_a_free_port_and_the_worker_is_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = WorkerSupervisor()
    seen = MagicMock()
    monkeypatch.setattr(s, "_load_whisper_config", WhisperConfig)
    monkeypatch.setattr("samwhispers.server.WhisperServerManager", seen)
    monkeypatch.setattr(supervisor, "free_port", lambda port: port + 1)
    s._start_whisper()
    assert seen.call_args.args[0].server_url == "http://localhost:8081"
    cmd = s._build_cmd()
    assert cmd[cmd.index("--server-url") + 1] == "http://localhost:8081"

    # The user turns to a server of their own
    s._stop_whisper()
    monkeypatch.setattr(s, "_load_whisper_config", lambda: WhisperConfig(managed=False))
    s._start_whisper()
    assert "--server-url" not in s._build_cmd()


def test_changing_the_model_does_not_wait_for_the_one_being_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    class Engine:
        uses_gpu = False

        def __init__(self, config: WhisperConfig) -> None:
            self.model = config.model_path
            self.stopped = threading.Event()

        def start(self) -> None:
            started.append(self.model)
            if self.model == "slow" and self.stopped.wait(20):
                raise RuntimeError("stopped")

        def stop(self) -> None:
            self.stopped.set()

    s = WorkerSupervisor()
    config = WhisperConfig(model_path="slow")
    monkeypatch.setattr(s, "_load_whisper_config", lambda: config)
    monkeypatch.setattr("samwhispers.server.WhisperServerManager", Engine)
    monkeypatch.setattr(supervisor, "free_port", lambda port: port)
    first = threading.Thread(target=s._start_whisper)
    with patch.object(supervisor, "notify") as told:
        first.start()
        while not started:
            time.sleep(0.01)
        config = WhisperConfig(model_path="fast")
        begin = time.monotonic()
        s.restart_whisper()
        first.join(5)
    assert started == ["slow", "fast"]
    assert time.monotonic() - begin < 5
    told.assert_not_called()  # nothing failed
