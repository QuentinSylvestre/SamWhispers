"""Tests for the entry point of the installed app."""

from __future__ import annotations

import subprocess
import sys

import pytest

from samwhispers import installed


@pytest.mark.parametrize(
    ("args", "module"),
    [
        (["worker", "--unmanaged-server"], "samwhispers.__main__.main"),
        (["overlay"], "samwhispers.overlay.main"),
        (["--foreground"], "samwhispers.installed._run_app"),
        ([], "samwhispers.installed._run_app"),
    ],
)
def test_one_program_plays_every_role(
    args: list[str], module: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(sys, "argv", ["SamWhispers", *args])
    monkeypatch.setattr(module, lambda: ran.append(module))
    installed.main()
    assert ran == [module]


def test_early_update_check_does_not_load_the_app() -> None:
    """It must work in a version whose other code is broken."""
    code = (
        "import sys, samwhispers.installed, samwhispers.updates, samwhispers.singleinstance;"
        "print([m for m in sys.modules if m.startswith('samwhispers.')])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = {m.removeprefix("samwhispers.") for m in eval(out.stdout)}
    assert loaded == {"installed", "updates", "launch", "history", "singleinstance"}
