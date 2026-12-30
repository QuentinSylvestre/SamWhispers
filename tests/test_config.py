"""Tests for configuration module."""

from __future__ import annotations

import warnings
import logging
from pathlib import Path

import pytest

from samwhispers.config import AppConfig, load_config


def test_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Loading with no file returns valid defaults."""
    monkeypatch.chdir(tmp_path)
    # Write minimal config to disable managed mode (avoids binary/model validation)
    (tmp_path / "config.toml").write_text("[whisper]\nmanaged = false\n")
    config = load_config()
    assert config.hotkey.key == "ctrl+shift+space"
    assert config.hotkey.mode == "hold"
    assert config.hotkey.language_key == "ctrl+shift+l"
    assert config.whisper.server_url == "http://localhost:8080"
    assert config.whisper.languages == ["auto"]
    assert config.audio.sample_rate == 16000
    assert config.cleanup.enabled is False
    assert config.inject.paste_delay == 0.1
    assert config.postprocess.trailing == "newline"


def test_load_valid_toml(tmp_path: Path) -> None:
    """Load a valid TOML config file."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[hotkey]\nkey = "alt+r"\nmode = "toggle"\n'
        '[whisper]\nserver_url = "http://localhost:9090"\nmanaged = false\n'
    )
    config = load_config(cfg)
    assert config.hotkey.key == "alt+r"
    assert config.hotkey.mode == "toggle"
    assert config.whisper.server_url == "http://localhost:9090"
    # Unset values keep defaults
    assert config.audio.sample_rate == 16000


def test_partial_config(tmp_path: Path) -> None:
    """Partial config merges with defaults."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[audio]\nmax_duration = 60.0\n[whisper]\nmanaged = false\n")
    config = load_config(cfg)
    assert config.audio.max_duration == 60.0
    assert config.audio.sample_rate == 16000  # default preserved


def test_missing_file_raises() -> None:
    """Explicit path to missing file raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        load_config("/nonexistent/config.toml")


def test_invalid_mode(tmp_path: Path) -> None:
    """Invalid hotkey mode raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[hotkey]\nmode = "bad"\n')
    with pytest.raises(ValueError, match="Invalid hotkey.mode"):
        load_config(cfg)


def test_invalid_provider(tmp_path: Path) -> None:
    """Invalid cleanup provider raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[cleanup]\nprovider = "google"\n[whisper]\nmanaged = false\n')
    with pytest.raises(ValueError, match="Invalid cleanup.provider"):
        load_config(cfg)


def test_cleanup_without_key_warns(tmp_path: Path) -> None:
    """Cleanup enabled with empty API key emits warning."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[cleanup]\nenabled = true\nprovider = "openai"\n[whisper]\nmanaged = false\n')
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        config = load_config(cfg)
        assert config.cleanup.enabled is True
        assert len(w) == 1
        assert "API key is empty" in str(w[0].message)


def test_cleanup_with_key_no_warning(tmp_path: Path) -> None:
    """Cleanup enabled with API key does not warn."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[cleanup]\nenabled = true\nprovider = "openai"\n'
        '[cleanup.openai]\napi_key = "sk-test"\n'
        "[whisper]\nmanaged = false\n"
    )
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        load_config(cfg)
        assert len(w) == 0


def test_full_config(tmp_path: Path) -> None:
    """Full config with old language field loads via backward compat."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[hotkey]\nkey = "ctrl+shift+space"\nmode = "hold"\n'
        '[whisper]\nserver_url = "http://localhost:8080"\nlanguage = "en"\nmanaged = false\n'
        "[audio]\nsample_rate = 16000\nmax_duration = 300.0\n"
        '[cleanup]\nenabled = false\nprovider = "openai"\n'
        '[cleanup.openai]\napi_key = ""\nmodel = "gpt-4o-mini"\n'
        'api_base = "https://api.openai.com/v1"\n'
        '[cleanup.anthropic]\napi_key = ""\nmodel = "claude-sonnet-4-20250514"\n'
        'api_base = "https://api.anthropic.com"\n'
        "[inject]\npaste_delay = 0.1\n"
    )
    config = load_config(cfg)
    assert isinstance(config, AppConfig)
    assert config.whisper.languages == ["en"]


def test_languages_list(tmp_path: Path) -> None:
    """Languages list is loaded correctly."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nlanguages = ["auto", "en", "fr"]\nmanaged = false\n')
    config = load_config(cfg)
    assert config.whisper.languages == ["auto", "en", "fr"]


def test_invalid_language_rejected(tmp_path: Path) -> None:
    """Invalid language code raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nlanguages = ["en", "zzzz"]\n')
    with pytest.raises(ValueError, match="Invalid language"):
        load_config(cfg)


def test_empty_languages_rejected(tmp_path: Path) -> None:
    """Empty languages list raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nlanguages = []\n")
    with pytest.raises(ValueError, match="must contain at least one entry"):
        load_config(cfg)


def test_backward_compat_language_to_languages(tmp_path: Path) -> None:
    """Old language string is converted to languages list."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nlanguage = "fr"\nmanaged = false\n')
    config = load_config(cfg)
    assert config.whisper.languages == ["fr"]


def test_languages_takes_precedence_over_language(tmp_path: Path) -> None:
    """When both language and languages are present, languages wins."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nlanguage = "en"\nlanguages = ["fr", "de"]\nmanaged = false\n')
    config = load_config(cfg)
    assert config.whisper.languages == ["fr", "de"]


def test_language_key_config(tmp_path: Path) -> None:
    """Language key hotkey is configurable."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[hotkey]\nlanguage_key = "alt+l"\n[whisper]\nmanaged = false\n')
    config = load_config(cfg)
    assert config.hotkey.language_key == "alt+l"


def test_whisper_config_defaults() -> None:
    """WhisperConfig dataclass has correct defaults for managed mode fields."""
    from samwhispers.config import WhisperConfig

    wc = WhisperConfig()
    assert wc.managed is True
    assert wc.server_bin == "tools/whisper.cpp/build/bin/whisper-server"
    assert wc.model_path == "tools/whisper.cpp/models/ggml-base.en.bin"


def test_managed_missing_binary_raises(tmp_path: Path) -> None:
    """managed=true with missing binary raises ValueError."""
    cfg = tmp_path / "config.toml"
    # Use explicit non-existent paths with forward slashes (TOML-safe)
    cfg.write_text(
        "[whisper]\nmanaged = true\n"
        'server_bin = "/nonexistent/whisper-server"\n'
        'model_path = "/nonexistent/model.bin"\n'
    )
    with pytest.raises(ValueError, match="whisper.server_bin not found"):
        load_config(cfg)


def test_managed_missing_model_raises(tmp_path: Path) -> None:
    """managed=true with missing model raises ValueError."""
    cfg = tmp_path / "config.toml"
    # Create a fake binary so we pass the binary check
    bin_path = tmp_path / "whisper-server"
    bin_path.write_bytes(b"fake")
    bin_path.chmod(0o755)
    model_path = tmp_path / "nonexistent.bin"
    # Use forward slashes for TOML compatibility on Windows
    bin_str = str(bin_path).replace("\\", "/")
    model_str = str(model_path).replace("\\", "/")
    cfg.write_text(
        f'[whisper]\nmanaged = true\nserver_bin = "{bin_str}"\nmodel_path = "{model_str}"\n'
    )
    with pytest.raises(ValueError, match="whisper.model_path not found"):
        load_config(cfg)


def test_managed_false_skips_validation(tmp_path: Path) -> None:
    """managed=false skips binary/model validation regardless of file existence."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[whisper]\nmanaged = false\n"
        'server_bin = "/nonexistent/whisper-server"\n'
        'model_path = "/nonexistent/model.bin"\n'
    )
    config = load_config(cfg)
    assert config.whisper.managed is False


def test_managed_nonexecutable_binary_raises(tmp_path: Path) -> None:
    """managed=true with non-executable binary raises ValueError on non-Windows."""
    import sys

    if sys.platform == "win32":
        pytest.skip("os.access X_OK always True on Windows")
    cfg = tmp_path / "config.toml"
    bin_path = tmp_path / "whisper-server"
    bin_path.write_bytes(b"fake")
    bin_path.chmod(0o644)  # not executable
    cfg.write_text(f'[whisper]\nmanaged = true\nserver_bin = "{bin_path}"\n')
    with pytest.raises(ValueError, match="not executable"):
        load_config(cfg)


def test_invalid_server_url_scheme_raises(tmp_path: Path) -> None:
    """Invalid server_url scheme raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nserver_url = "ftp://localhost:8080"\nmanaged = false\n')
    with pytest.raises(ValueError, match="Invalid whisper.server_url scheme"):
        load_config(cfg)


def test_invalid_server_url_port_raises(tmp_path: Path) -> None:
    """Invalid server_url port raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nserver_url = "http://localhost:99999"\nmanaged = false\n')
    with pytest.raises(ValueError, match="whisper.server_url port"):
        load_config(cfg)


def test_valid_server_url_accepted(tmp_path: Path) -> None:
    """Valid http server_url passes validation."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nserver_url = "http://127.0.0.1:9090"\nmanaged = false\n')
    config = load_config(cfg)
    assert config.whisper.server_url == "http://127.0.0.1:9090"


def test_invalid_trailing_raises(tmp_path: Path) -> None:
    """Invalid postprocess.trailing raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[postprocess]\ntrailing = "invalid"\n[whisper]\nmanaged = false\n')
    with pytest.raises(ValueError, match="Invalid postprocess.trailing"):
        load_config(cfg)


# --- Phase 1: Vocabulary config tests ---


def test_vocabulary_global_words(tmp_path: Path) -> None:
    """Load config with global vocabulary words."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\n[vocabulary]\nwords = ["RSSI", "pynput"]\n')
    config = load_config(cfg)
    assert config.vocabulary.words == ["RSSI", "pynput"]


def test_vocabulary_empty_default(tmp_path: Path) -> None:
    """No vocabulary section gives empty defaults."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n")
    config = load_config(cfg)
    assert config.vocabulary.words == []


def test_vocabulary_merged_with_defaults(tmp_path: Path) -> None:
    """Partial vocabulary config merges correctly with defaults."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\n[vocabulary]\nwords = ["RSSI"]\n')
    config = load_config(cfg)
    assert config.vocabulary.words == ["RSSI"]


# --- Phase 2: Filler config tests ---


def test_filler_defaults(tmp_path: Path) -> None:
    """No [filler] section gives enabled=True, words=[]."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n")
    config = load_config(cfg)
    assert config.filler.enabled is True
    assert config.filler.words == []


def test_filler_disabled(tmp_path: Path) -> None:
    """[filler] enabled = false disables filler removal."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n[filler]\nenabled = false\n")
    config = load_config(cfg)
    assert config.filler.enabled is False


def test_filler_custom_words(tmp_path: Path) -> None:
    """[filler] words = ["hum", "bof"] loads custom words."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\n[filler]\nwords = ["hum", "bof"]\n')
    config = load_config(cfg)
    assert config.filler.words == ["hum", "bof"]


def test_settings_from_older_versions_are_ignored_and_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An old config still loads; the log says what no longer applies."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\nlanguage = "fr"\n'
        "[vad]\nenabled = true\nthreshold = 0.6\n"
        "[postprocess]\ntrim = false\n"
        '[vocabulary]\nwords = ["RSSI"]\n[vocabulary.fr]\nwords = ["BLE"]\n'
        '[snippets.items]\nsig = "Best regards"\n'
    )
    with caplog.at_level(logging.WARNING, logger="samwhispers"):
        config = load_config(cfg)
    assert config.whisper.languages == ["fr"]
    assert config.vocabulary.words == ["RSSI"]
    assert caplog.messages == [
        "Ignoring settings this version doesn't have: "
        "postprocess.trim, vad.enabled, vad.threshold, vocabulary.fr.words"
    ]


# --- Accent config tests ---


def test_accent_valid(tmp_path: Path) -> None:
    """whisper.accent = 'fr' loads successfully."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\naccent = "fr"\n')
    config = load_config(cfg)
    assert config.whisper.accent == "fr"


def test_accent_invalid_code(tmp_path: Path) -> None:
    """Invalid accent code raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\naccent = "zzzz"\n')
    with pytest.raises(ValueError, match="Invalid whisper.accent"):
        load_config(cfg)


def test_accent_auto_rejected(tmp_path: Path) -> None:
    """whisper.accent = 'auto' is rejected."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\naccent = "auto"\n')
    with pytest.raises(ValueError, match="Invalid whisper.accent"):
        load_config(cfg)


def test_accent_empty_default(tmp_path: Path) -> None:
    """No accent field gives empty string default."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n")
    config = load_config(cfg)
    assert config.whisper.accent == ""


def test_accent_prompt_requires_accent(tmp_path: Path) -> None:
    """accent_prompt without accent raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\naccent_prompt = "some text"\n')
    with pytest.raises(ValueError, match="whisper.accent_prompt requires whisper.accent"):
        load_config(cfg)


def test_accent_prompt_with_accent(tmp_path: Path) -> None:
    """Both accent and accent_prompt set loads successfully."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\naccent = "fr"\naccent_prompt = "Custom accent text"\n'
    )
    config = load_config(cfg)
    assert config.whisper.accent == "fr"
    assert config.whisper.accent_prompt == "Custom accent text"


def test_accent_noop_warning(tmp_path: Path) -> None:
    """accent matching all configured languages emits UserWarning."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\nlanguages = ["fr"]\naccent = "fr"\n')
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        load_config(cfg)
        assert len(w) == 1
        assert "accent prompt will never be active" in str(w[0].message)


def test_accent_prompt_whitespace_only(tmp_path: Path) -> None:
    """Whitespace-only accent_prompt without accent does not raise (strip produces empty string)."""
    cfg = tmp_path / "config.toml"
    cfg.write_text('[whisper]\nmanaged = false\naccent_prompt = "   "\n')
    # Whitespace-only should NOT raise (strip() produces empty string)
    config = load_config(cfg)
    assert config.whisper.accent_prompt == "   "


def test_language_names_covers_all_languages() -> None:
    """LANGUAGE_NAMES covers all WHISPER_LANGUAGES except 'auto'."""
    from samwhispers.config import LANGUAGE_NAMES, WHISPER_LANGUAGES

    expected = WHISPER_LANGUAGES - {"auto"}
    assert expected == set(LANGUAGE_NAMES.keys())


# --- Snippet config tests ---


def test_snippet_config_defaults(tmp_path: Path) -> None:
    """Default snippet config has empty items and bias_recognition=True."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n")
    config = load_config(cfg)
    assert config.snippets.items == {}
    assert config.snippets.bias_recognition is True
    assert config.snippets.enabled is True


def test_snippet_config_parsed(tmp_path: Path) -> None:
    """Snippet items parsed from TOML nested sub-table."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\n\n'
        '[snippets]\nbias_recognition = false\n\n'
        '[snippets.items]\n'
        '"my address" = "123 Main St"\n'
        'sig = "Best regards"\n'
    )
    config = load_config(cfg)
    assert config.snippets.items == {"my address": "123 Main St", "sig": "Best regards"}
    assert config.snippets.bias_recognition is False


def test_snippet_empty_trigger_rejected(tmp_path: Path) -> None:
    """Empty trigger string raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\n\n'
        '[snippets.items]\n'
        '"" = "something"\n'
    )
    with pytest.raises(ValueError, match="trigger must not be empty"):
        load_config(cfg)


def test_snippet_empty_expansion_rejected(tmp_path: Path) -> None:
    """Empty expansion string raises ValueError."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\n\n'
        '[snippets.items]\n'
        'sig = ""\n'
    )
    with pytest.raises(ValueError, match="expansion.*must not be empty"):
        load_config(cfg)


def test_snippet_config_roundtrip(tmp_path: Path) -> None:
    """Snippet config survives to_toml_dict → build_config round-trip."""
    from samwhispers.config import build_config
    from samwhispers.webconfig import to_toml_dict

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[whisper]\nmanaged = false\n\n'
        '[snippets]\nbias_recognition = true\n\n'
        '[snippets.items]\naddr = "123 Main"\n'
    )
    config = load_config(cfg)
    d = to_toml_dict(config)
    rebuilt = build_config(d, validate=False)
    assert rebuilt.snippets.items == {"addr": "123 Main"}
    assert rebuilt.snippets.bias_recognition is True





@pytest.mark.parametrize("key", ["ctrl+foo", "", "insert", "ctrl+"])
def test_invalid_hotkey_rejected(tmp_path: Path, key: str) -> None:
    """A hotkey the listener can't parse is refused when saving, not at worker start."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[hotkey]\nkey = "{key}"\n[whisper]\nmanaged = false\n')
    with pytest.raises(ValueError, match="Invalid hotkey.key"):
        load_config(str(cfg))


def test_empty_language_key_means_no_shortcut(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text('[hotkey]\nlanguage_key = ""\n[whisper]\nmanaged = false\n')
    assert load_config(str(cfg)).hotkey.language_key == ""


@pytest.mark.parametrize(
    "setting", ["audio.max_duration", "audio.sample_rate", "inject.paste_delay"]
)
def test_negative_numbers_rejected_by_name(tmp_path: Path, setting: str) -> None:
    """The settings page finds the field to show from the name in the message."""
    section, key = setting.split(".")
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[whisper]\nmanaged = false\n[{section}]\n{key} = -1\n")
    with pytest.raises(ValueError, match=setting):
        load_config(cfg)


def test_fractional_history_size_rejected(tmp_path: Path) -> None:
    """SQLite refuses it on every save, so history would silently stop."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[whisper]\nmanaged = false\n[history]\nmax_entries = 100.5\n")
    with pytest.raises(ValueError, match="history.max_entries"):
        load_config(cfg)
