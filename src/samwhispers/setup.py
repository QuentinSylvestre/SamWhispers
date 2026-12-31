"""First start of the installed app: fetch a speech model, then start dictation.

Runs in the app rather than in the page, so closing the page doesn't stop it.
"""

from __future__ import annotations

import logging
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from samwhispers.downloads import check_space, fetch
from samwhispers.model_manifest import VAD_ARTIFACT, WHISPER_MANIFEST, verify_file
from samwhispers.webconfig import current_app_config, load_config_dict, save_config_dict

if TYPE_CHECKING:
    from samwhispers.supervisor import WorkerSupervisor

log = logging.getLogger("samwhispers.setup")

# What the welcome page offers: (English only, any language)
CHOICES = {"fast": ("base.en", "base"), "accurate": ("small.en", "small")}


class FirstSetup:
    def __init__(self, supervisor: WorkerSupervisor, config_path: str | Path | None) -> None:
        self._supervisor = supervisor
        self._config_path = config_path
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "running": False, "downloaded": 0, "total": 0, "done": False, "error": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _set(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def _progress(self, before: int, done: int, _total: int) -> None:
        self._set(downloaded=before + done)

    def start(self, quality: str, english_only: bool) -> None:
        if quality not in CHOICES:
            raise ValueError(f"Unknown choice: {quality!r}")
        name = CHOICES[quality][0 if english_only else 1]
        with self._lock:
            if self._state["running"]:
                raise RuntimeError("The download is already running")
            self._state = {
                "running": True, "downloaded": 0, "total": 0, "done": False, "error": None,
            }
        threading.Thread(
            target=self._run, args=(name, english_only), daemon=True, name="first-setup"
        ).start()

    def _run(self, name: str, english_only: bool) -> None:
        self._supervisor.downloading = True
        try:
            self._install(name, english_only)
        except Exception as exc:
            log.exception("First setup failed")
            self._set(running=False, error=str(exc) or type(exc).__name__)
            return
        finally:
            self._supervisor.downloading = False
        self._set(running=False, done=True)
        self._supervisor.start_in_background()

    def _install(self, name: str, english_only: bool) -> None:
        folder = Path(current_app_config(self._config_path).whisper.model_path).parent
        wanted = [
            a for a in (VAD_ARTIFACT, WHISPER_MANIFEST[name])
            if not (folder / a.filename).is_file()
            or not verify_file(folder / a.filename, a.sha256)
        ]
        total = sum(a.size or 0 for a in wanted)
        self._set(total=total)
        check_space(folder, total)
        before = 0
        for artifact in wanted:
            fetch(
                artifact.url, folder / artifact.filename, artifact.sha256,
                partial(self._progress, before),
            )
            before += artifact.size or 0
        config = load_config_dict(self._config_path)
        config["whisper"]["model_path"] = str(folder / WHISPER_MANIFEST[name].filename)
        config["whisper"]["languages"] = ["en"] if english_only else ["auto"]
        save_config_dict(config, self._config_path)
