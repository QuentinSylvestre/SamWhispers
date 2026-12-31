"""Tests for the updates of the installed app."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from samwhispers import updates


def _manager(version: str | None) -> MagicMock:
    manager = MagicMock()
    release = SimpleNamespace(Version=version, NotesMarkdown="- better")
    manager.check_for_updates.return_value = (
        SimpleNamespace(TargetFullRelease=release) if version else None
    )
    return manager


@pytest.fixture
def updater(monkeypatch: pytest.MonkeyPatch) -> Any:
    app = SimpleNamespace(busy=False, quits=0, ready=[], manager=_manager("0.3.0"))
    monkeypatch.setattr(updates, "_manager", lambda: app.manager)

    def quit_app() -> None:
        app.quits += 1

    app.updater = updates.Updater(lambda: app.busy, quit_app, app.ready.append)
    return app


def test_new_version_is_downloaded_and_announced_once_but_not_installed(updater: Any) -> None:
    updater.updater._check_once()
    updater.updater._check_once()  # a day later
    assert updater.ready == ["0.3.0"]
    assert updater.updater.ready_version == "0.3.0"
    assert updater.updater.status()["notes"] == "- better"
    updater.manager.download_updates.assert_called_once()
    updater.manager.wait_exit_then_apply_updates.assert_not_called()
    assert updater.quits == 0


def test_no_restart_during_a_dictation(updater: Any) -> None:
    updater.updater._check_once()
    updater.busy = True
    with pytest.raises(RuntimeError, match="dictation"):
        updater.updater.restart_to_update([])
    assert updater.quits == 0
    updater.busy = False
    updater.updater.restart_to_update(["--foreground"])
    call = updater.manager.wait_exit_then_apply_updates.call_args
    assert call.kwargs["restart_args"] == ["--foreground"] and call.kwargs["restart"]
    assert updater.quits == 1


def test_second_click_does_not_start_a_second_install(updater: Any) -> None:
    updater.updater._check_once()
    updater.updater.restart_to_update([])
    with pytest.raises(ValueError):
        updater.updater.restart_to_update([])
    updater.manager.wait_exit_then_apply_updates.assert_called_once()


def test_failed_check_is_shown_and_keeps_a_version_downloaded_earlier(updater: Any) -> None:
    updater.updater._check_once()
    updater.manager.check_for_updates.side_effect = OSError("no network")
    updater.updater._check_once()
    assert updater.updater.status()["error"] == "no network"
    assert updater.updater.ready_version == "0.3.0"


def test_source_copy_never_checks(updater: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    thread = MagicMock()
    monkeypatch.setattr(updates.threading, "Thread", thread)
    updater.updater.start()
    thread.assert_not_called()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    updater.updater.start()
    thread.assert_called_once()


def test_newer_version_is_installed_first_after_a_failed_start(updater: Any) -> None:
    updates.update_before_start([])
    updater.manager.check_for_updates.assert_not_called()  # nothing failed

    updates.mark_starting()  # and never "started"
    updates.update_before_start(["--foreground"])
    call = updater.manager.apply_updates_and_restart_with_args.call_args
    assert call.args[0].Version == "0.3.0" and call.args[1] == ["--foreground"]

    # The install failed: the old version is started again, and must not loop
    updater.manager.reset_mock()
    updates.update_before_start([])
    updates.mark_starting()
    updates.update_before_start([])
    updater.manager.apply_updates_and_restart_with_args.assert_not_called()

    updater.manager.check_for_updates.return_value.TargetFullRelease.Version = "0.3.1"
    updates.update_before_start([])
    updater.manager.apply_updates_and_restart_with_args.assert_called_once()

    updater.manager.reset_mock()
    updates.mark_started()
    updates.update_before_start([])
    updater.manager.check_for_updates.assert_not_called()


def test_start_goes_on_when_the_early_check_finds_nothing_or_fails(updater: Any) -> None:
    updates.mark_starting()
    for problem in (None, OSError("no network")):
        updater.manager = _manager(None)
        updater.manager.check_for_updates.side_effect = problem
        updates.update_before_start([])
        updater.manager.apply_updates_and_restart_with_args.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="the folder is private on Windows")
def test_packages_another_user_could_replace_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updates, "_LINUX_PACKAGES", tmp_path / "velopack")
    assert updates.packages_are_safe()
    (tmp_path / "velopack" / updates.PACK_ID).chmod(0o777)
    assert not updates.packages_are_safe()
