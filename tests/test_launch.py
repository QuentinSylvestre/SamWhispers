"""Tests for how SamWhispers starts its own processes, from source and installed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from samwhispers import autostart, bootstrap, launch, runtime, server
from samwhispers import supervisor as sup


def _argv_seen_by_child(cmd: list[str] | str, tmp_path: Path) -> list[str]:
    """Run a launch command with a stand-in for the supervisor; return its sys.argv."""
    package = tmp_path / "stub" / "samwhispers"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    out = tmp_path / "argv.json"
    (package / "supervisor.py").write_text(
        f"import json, sys\ndef main():\n    open({str(out)!r}, 'w').write(json.dumps(sys.argv))\n"
    )
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=30, cwd=tmp_path / "stub",
        env={**os.environ, "PYTHONPATH": str(tmp_path / "stub")},
    )
    assert out.exists(), result.stderr
    argv: list[str] = json.loads(out.read_text())
    return argv


@pytest.mark.parametrize("name", [r"C:\Users\new\config.toml", "/home/o'brien/config.toml", "a b.toml"])
def test_relaunch_keeps_any_config_path(name: str, tmp_path: Path) -> None:
    args = MagicMock(config=name, verbose=True, no_tray=False, no_web=False, web_port=9000)
    with patch.object(launch.subprocess, "Popen") as popen:
        sup._relaunch_detached(args)
    argv = _argv_seen_by_child(popen.call_args.args[0], tmp_path)
    assert argv[1:] == ["--foreground", "--config", name, "--verbose", "--web-port", "9000"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows login entry")
def test_autostart_start_launches_the_supervisor(tmp_path: Path) -> None:
    with patch.object(launch.subprocess, "Popen") as popen:
        autostart._start_windows()
    assert _argv_seen_by_child(popen.call_args.args[0], tmp_path)[1:] == ["--foreground"]


@pytest.mark.skipif(sys.platform != "win32", reason="Visual Studio output layout")
def test_setup_finds_the_engine_visual_studio_built(tmp_path: Path) -> None:
    built = tmp_path / "build" / "bin" / "Release" / "whisper-server.exe"
    built.parent.mkdir(parents=True)
    built.write_bytes(b"x")
    # Both what setup writes now and what it wrote before
    for written in (bootstrap.server_bin_path(tmp_path), tmp_path / "build/bin/whisper-server.exe"):
        assert Path(server._resolve_server_bin(str(written))) == built


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file permissions")
def test_private_file_is_recognised_under_the_users_folder(tmp_path: Path) -> None:
    folder = tmp_path / "Users"
    folder.mkdir()
    path = folder / "runtime.json"
    path.write_text("{}")
    assert runtime._set_private(path)
    assert runtime._permissions_private(path)
    assert path.read_text() == "{}"
    # S-1-1-0 is Everyone, whatever the language of Windows
    subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    assert not runtime._permissions_private(path)


def test_installed_copy_starts_its_own_program_by_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("APPIMAGE", "/apps/SamWhispers.AppImage")
    assert launch.worker_command("--x") == [sys.executable, "worker", "--x"]
    assert launch.overlay_command() == [sys.executable, "overlay"]
    # Not the program inside the AppImage: it disappears when this process ends
    assert launch.supervisor_command("-f") == ["/apps/SamWhispers.AppImage", "-f"]


def test_started_programs_do_not_load_the_bundled_libraries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_x/_internal:/mine")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/mine")
    monkeypatch.setenv("PYINSTALLER_RESET_ENVIRONMENT", "")
    launch.use_system_libraries()
    assert os.environ["LD_LIBRARY_PATH"] == "/mine"
    if sys.platform == "linux":  # else the overlay can't load its window library
        assert os.environ["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_x/_internal")
    launch.use_system_libraries()
    assert "LD_LIBRARY_PATH" not in os.environ


@pytest.mark.parametrize("folder", ["/tmp/.mount_SamWhiAbCdEf/usr/bin", None])
def test_new_version_leaves_the_folder_of_the_old_one(
    folder: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def getcwd() -> str:
        if folder is None:
            raise OSError(107, "Transport endpoint is not connected")
        return folder

    moved: list[Path] = []
    monkeypatch.setattr(launch.os, "getcwd", getcwd)
    monkeypatch.setattr(launch.os, "chdir", moved.append)
    launch.leave_old_version_folder()
    assert moved == [Path.home()]


def test_bundled_library_is_found_without_the_system_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ctypes import util

    monkeypatch.setattr(util, "find_library", lambda name: "system" if name == "c" else None)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    (tmp_path / "libportaudio.so.2").touch()
    launch.find_bundled_libraries()
    assert util.find_library("portaudio") == str(tmp_path / "libportaudio.so.2")
    assert util.find_library("c") == "system"
