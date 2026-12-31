"""Tests for the first start of the installed app and for its downloads."""

from __future__ import annotations

import hashlib
import tomllib
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from samwhispers import downloads, setup
from samwhispers.config import installed_config_path, load_config, write_installed_config
from samwhispers.supervisor import WorkerState, WorkerSupervisor


@pytest.fixture(autouse=True)
def _installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.frozen", True, raising=False)
    engine = tmp_path / "engine-binary"
    engine.write_bytes(b"x")
    engine.chmod(0o755)
    monkeypatch.setattr("samwhispers.engine.built_in_engine", lambda: engine)


def test_installed_app_ignores_the_settings_of_a_source_copy(tmp_path: Path) -> None:
    Path("config.toml").write_text('[hotkey]\nkey = "f9"\n')  # in the current folder
    write_installed_config()
    installed_config_path().write_text(
        installed_config_path().read_text() + '[hotkey]\nkey = "f8"\n'
    )
    write_installed_config()  # never overwrites
    model = Path(tomllib.loads(installed_config_path().read_text())["whisper"]["model_path"])
    model.parent.mkdir(parents=True)
    model.write_bytes(b"x")
    assert load_config().hotkey.key == "f8"


def test_fresh_install_waits_for_a_model_then_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    write_installed_config()
    contents = {"base": b"model" * 99, "vad": b"filter"}

    def fake(artifact: object, data: bytes) -> object:
        return replace(artifact, sha256=hashlib.sha256(data).hexdigest(), size=len(data))  # type: ignore[type-var]

    base = fake(setup.WHISPER_MANIFEST["base"], contents["base"])
    vad = fake(setup.VAD_ARTIFACT, contents["vad"])
    monkeypatch.setitem(setup.WHISPER_MANIFEST, "base", base)  # type: ignore[arg-type]
    monkeypatch.setattr(setup, "VAD_ARTIFACT", vad)

    s = WorkerSupervisor()
    spawn = MagicMock()
    monkeypatch.setattr(s, "_spawn", spawn)
    s.start()
    assert s.state == WorkerState.SETUP
    spawn.assert_not_called()

    s.restart()  # from the tray, meanwhile: there is nothing to restart yet
    s.pause()
    assert s.state == WorkerState.SETUP
    spawn.assert_not_called()

    monkeypatch.setattr(s, "start_in_background", s.start)
    monkeypatch.setattr(s, "_start_whisper", lambda: None)
    monkeypatch.setattr(s, "_start_startup_overlay", lambda: None)
    first = setup.FirstSetup(s, None)
    with respx.mock:
        respx.get(base.url).mock(return_value=httpx.Response(200, content=contents["base"]))  # type: ignore[attr-defined]
        respx.get(vad.url).mock(return_value=httpx.Response(200, content=contents["vad"]))  # type: ignore[attr-defined]
        first._run("base", english_only=False)
    assert first.status()["error"] is None
    assert first.status()["downloaded"] == first.status()["total"]
    assert not s.needs_setup()
    spawn.assert_called_once_with()
    assert s.state == WorkerState.STARTING
    s._stop_event.set()


@respx.mock
def test_damaged_download_is_never_left_behind(tmp_path: Path) -> None:
    respx.get("https://x.test/f").mock(return_value=httpx.Response(200, content=b"wrong"))
    with pytest.raises(RuntimeError, match="intact"):
        downloads.fetch("https://x.test/f", tmp_path / "d" / "f", "0" * 64, lambda *_: None)
    assert list((tmp_path / "d").iterdir()) == []


def test_download_that_does_not_fit_is_refused(tmp_path: Path) -> None:
    with pytest.raises(downloads.NotEnoughSpace):
        downloads.check_space(tmp_path, 10**18)
