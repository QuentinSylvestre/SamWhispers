"""Tests for the NVIDIA support of the installed app."""

from __future__ import annotations

import hashlib
import io
import sys
import tomllib
import zipfile
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import respx

from samwhispers import engine, gpu
from samwhispers.config import installed_config_path, write_installed_config

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="NVIDIA download is Windows only")


class Supervisor:
    """Uses the card or not, whatever engine it is given."""

    busy = False
    stopping = False
    downloading = False
    engine_problem: str | None = None

    def __init__(self, uses_gpu: bool) -> None:
        self.uses_gpu = uses_gpu
        self.engines: list[str] = []

    def apply_config_change(self, restart_whisper: bool) -> None:
        self.engines.append(_chosen())


def _chosen() -> str:
    config = tomllib.loads(installed_config_path().read_text(encoding="utf-8"))
    return str(config["whisper"]["server_bin"])


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> bytes:
    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr(gpu, "find_nvidia_card", lambda: "RTX")
    built_in = tmp_path / "engine-binary"
    built_in.write_bytes(b"x")
    built_in.chmod(0o755)
    monkeypatch.setattr("samwhispers.engine.built_in_engine", lambda: built_in)
    write_installed_config()
    config = tomllib.loads(installed_config_path().read_text(encoding="utf-8"))
    model = Path(config["whisper"]["model_path"])
    model.parent.mkdir(parents=True)
    model.write_bytes(b"x")

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(f"Release/{engine.nvidia_engine().name}", "engine")
        z.writestr("Release/whisper-server.exe", "engine")
        z.writestr("Release/../../../../escaped.dll", "library")
    monkeypatch.setattr(
        gpu, "NVIDIA_ARCHIVE",
        replace(
            engine.NVIDIA_ARCHIVE, sha256=hashlib.sha256(data.getvalue()).hexdigest(),
            size=1, unpacked=1,
        ),
    )
    # The files are named as on Windows, whatever runs the tests
    monkeypatch.setattr(engine, "_binary", lambda folder: folder / "whisper-server.exe")
    old = engine.nvidia_engine("b1").parent
    old.mkdir(parents=True)
    (old / "whisper-server.exe").write_bytes(b"x")
    return data.getvalue()


def _install(sup: Supervisor, data: bytes) -> gpu.GpuSupport:
    support = gpu.GpuSupport(sup, None)  # type: ignore[arg-type]
    assert support.status()["outdated"]
    with respx.mock:
        respx.get(engine.NVIDIA_ARCHIVE.url).mock(return_value=httpx.Response(200, content=data))
        support._run()
    return support


def test_install_switches_to_the_card(archive: bytes, tmp_path: Path) -> None:
    sup = Supervisor(uses_gpu=True)
    status = _install(sup, archive).status()
    assert status["error"] is None and status["in_use"] and not status["outdated"]
    assert _chosen() == "nvidia"
    folder = engine.nvidia_engine().parent
    assert {p.name for p in folder.iterdir()} == {"whisper-server.exe", "escaped.dll"}
    # Only the new version is kept, and the archive is gone
    assert [p.name for p in engine.nvidia_folders().iterdir()] == [folder.name]
    assert not list(tmp_path.glob("escaped.dll"))


def test_closing_the_app_during_the_check_keeps_the_choice(archive: bytes) -> None:
    sup = Supervisor(uses_gpu=False)
    sup.stopping = True
    _install(sup, archive)
    assert _chosen() == "nvidia"


def test_install_goes_back_to_the_processor_if_the_card_is_not_used(archive: bytes) -> None:
    sup = Supervisor(uses_gpu=False)
    status = _install(sup, archive).status()
    assert "could not be used" in status["error"]
    assert sup.engines == ["nvidia", "built-in"]
    assert _chosen() == "built-in"
