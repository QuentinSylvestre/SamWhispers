"""Shared test fixtures."""

from __future__ import annotations

import functools
import ssl
from pathlib import Path

import pytest

# Every httpx client loads the CA bundle (~0.7s). Load it once for the whole run.
ssl.create_default_context = functools.cache(ssl.create_default_context)


@pytest.fixture(autouse=True)
def _isolated_data_dir(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep tests away from the user's real history, lock, runtime files and models.

    The app also looks for config.toml and tools/ in the current folder, so tests
    must not run in the checkout: one that deletes a model would delete a real one.
    """
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))
    data = tmp_path / "_appdata"
    monkeypatch.setenv("LOCALAPPDATA", str(data))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
