"""Tests for the web config read/validate/write helpers."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from samwhispers.config import build_config
from samwhispers.webconfig import (
    REDACTED,
    load_config_dict,
    merge_redacted_secrets,
    requires_restart,
    save_config_dict,
    sanitize_secret_values,
    to_toml_dict,
    validate_config_dict,
)


def test_load_defaults_when_no_file(tmp_path: Path) -> None:
    data = load_config_dict(tmp_path / "missing.toml")
    assert data["hotkey"]["key"] == "ctrl+shift+space"
    assert data["whisper"]["languages"] == ["auto"]
    assert data["history"]["enabled"] is True


def test_load_config_redacts_existing_provider_keys(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "[whisper]",
                "managed = false",
                "[cleanup.openai]",
                'api_key = "sk-secret"',
                "[cleanup.anthropic]",
                'api_key = "ant-secret"',
            ]
        ),
        encoding="utf-8",
    )

    data = load_config_dict(path)

    assert data["cleanup"]["openai"]["api_key"] == REDACTED
    assert data["cleanup"]["anthropic"]["api_key"] == REDACTED


def test_merge_redacted_secrets_preserves_existing_values() -> None:
    posted = {"cleanup": {"openai": {"api_key": REDACTED}, "anthropic": {"api_key": ""}}}
    existing = {
        "cleanup": {
            "openai": {"api_key": "sk-existing"},
            "anthropic": {"api_key": "ant-existing"},
        }
    }

    merged = merge_redacted_secrets(posted, existing)

    assert merged["cleanup"]["openai"]["api_key"] == "sk-existing"
    assert merged["cleanup"]["anthropic"]["api_key"] == ""


def test_save_redacted_config_preserves_existing_secret(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "[whisper]",
                "managed = false",
                "[cleanup.openai]",
                'api_key = "sk-existing"',
            ]
        ),
        encoding="utf-8",
    )
    data = load_config_dict(path)
    data["hotkey"]["key"] = "ctrl+alt+s"

    save_config_dict(data, path)

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    assert raw["cleanup"]["openai"]["api_key"] == "sk-existing"
    assert raw["hotkey"]["key"] == "ctrl+alt+s"


def test_save_config_explicitly_clears_secret(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "[whisper]",
                "managed = false",
                "[cleanup.openai]",
                'api_key = "sk-existing"',
            ]
        ),
        encoding="utf-8",
    )
    data = load_config_dict(path)
    data["cleanup"]["openai"]["api_key"] = ""

    save_config_dict(data, path)

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    assert raw["cleanup"]["openai"]["api_key"] == ""


def test_save_config_explicitly_replaces_secret(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "\n".join(
            [
                "[whisper]",
                "managed = false",
                "[cleanup.openai]",
                'api_key = "sk-existing"',
            ]
        ),
        encoding="utf-8",
    )
    data = load_config_dict(path)
    data["cleanup"]["openai"]["api_key"] = "sk-replacement"

    save_config_dict(data, path)

    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    assert raw["cleanup"]["openai"]["api_key"] == "sk-replacement"


def test_sanitize_secret_values_removes_provider_keys() -> None:
    data = {"cleanup": {"openai": {"api_key": "sk-secret"}, "anthropic": {"api_key": ""}}}

    assert sanitize_secret_values("bad sk-secret value", data) == "bad [redacted] value"


def test_history_settings_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    data = load_config_dict(path)
    data["whisper"]["managed"] = False
    data["history"]["enabled"] = False
    data["history"]["max_entries"] = 50
    save_config_dict(data, path)
    reloaded = load_config_dict(path)
    assert reloaded["history"]["enabled"] is False
    assert reloaded["history"]["max_entries"] == 50


def test_translation_settings_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    data = load_config_dict(path)
    data["whisper"]["managed"] = False
    data["translation"]["enabled"] = True
    data["translation"]["target_language"] = "fr"
    save_config_dict(data, path)
    reloaded = load_config_dict(path)
    assert reloaded["translation"]["enabled"] is True
    assert reloaded["translation"]["target_language"] == "fr"


def test_translation_rejects_auto_target(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    data = load_config_dict(path)
    data["whisper"]["managed"] = False
    data["translation"]["target_language"] = "auto"
    with pytest.raises(ValueError):
        save_config_dict(data, path)


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    data = load_config_dict(path)
    data["hotkey"]["key"] = "ctrl+alt+s"
    data["whisper"]["languages"] = ["en", "fr"]
    data["whisper"]["managed"] = False  # avoid binary/model file checks
    save_config_dict(data, path)

    assert path.is_file()
    reloaded = load_config_dict(path)
    assert reloaded["hotkey"]["key"] == "ctrl+alt+s"
    assert reloaded["whisper"]["languages"] == ["en", "fr"]


def test_config_is_backed_up_once_before_old_settings_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    original = "# my notes\n[whisper]\nmanaged = false\n[vad]\nenabled = true\n"
    path.write_text(original)
    save_config_dict(load_config_dict(path), path)
    save_config_dict(load_config_dict(path), path)
    assert "vad" not in tomllib.loads(path.read_text())
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml", "config.toml.bak"]
    assert (tmp_path / "config.toml.bak").read_text() == original


def test_backup_never_overwrites_an_earlier_one(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("[whisper]\nmanaged = false\n[vad]\nenabled = true\n")
    (tmp_path / "config.toml.bak").write_text("mine")
    save_config_dict(load_config_dict(path), path)
    assert (tmp_path / "config.toml.bak").read_text() == "mine"
    assert "vad" in (tmp_path / "config.toml.bak2").read_text()


def test_save_rejects_invalid_config(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    data = load_config_dict(path)
    data["hotkey"]["mode"] = "nonsense"
    with pytest.raises(ValueError):
        save_config_dict(data, path)
    assert not path.is_file()  # nothing written on validation failure


def test_to_toml_dict_shape() -> None:
    cfg = build_config({"whisper": {"managed": False}, "vocabulary": {"words": ["x"]}})
    out = to_toml_dict(cfg)
    assert out["cleanup"]["openai"]["model"]
    assert out["vocabulary"]["words"] == ["x"]


def test_requires_restart_detects_change() -> None:
    base = build_config({"whisper": {"managed": False}})
    same = build_config({"whisper": {"managed": False}})
    changed = build_config({"whisper": {"managed": False}, "hotkey": {"key": "ctrl+x"}})
    assert requires_restart(base, same) is False
    assert requires_restart(base, changed) is True


def test_validate_config_dict_returns_appconfig() -> None:
    cfg = validate_config_dict({"whisper": {"managed": False}, "audio": {"sample_rate": 8000}})
    assert cfg.audio.sample_rate == 8000


def test_processor_build_from_setup_stays_selectable_after_choosing_the_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from samwhispers.bootstrap import server_bin_path
    from samwhispers.history import resolve_data_dir
    from samwhispers.webconfig import list_whisper_models, list_whisper_servers

    monkeypatch.chdir(tmp_path)
    cpu = server_bin_path(resolve_data_dir() / "whisper.cpp")
    model = resolve_data_dir() / "models" / "ggml-base.bin"
    gpu = tmp_path / "tools" / "whisper-cuda" / "whisper-server.exe"
    for file in (cpu, model, gpu, gpu.with_name("ggml-cuda.dll")):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"x")
    config = tmp_path / "config.toml"
    config.write_text(f"[whisper]\nserver_bin = '{gpu}'\nmodel_path = 'elsewhere/big.bin'\n")
    assert [s["label"] for s in list_whisper_servers(config)] == ["NVIDIA GPU", "Processor (CPU)"]
    assert str(model) in [m["path"] for m in list_whisper_models(config)]
