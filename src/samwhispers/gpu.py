"""NVIDIA support for the installed Windows app: download, check, switch on."""

from __future__ import annotations

import logging
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from samwhispers import launch
from samwhispers.downloads import check_space, fetch
from samwhispers.engine import (
    BUILT_IN,
    NVIDIA,
    NVIDIA_ARCHIVE,
    installed_nvidia_engine,
    nvidia_engine,
    nvidia_folders,
)
from samwhispers.webconfig import current_app_config, load_config_dict, save_config_dict

if TYPE_CHECKING:
    from samwhispers.supervisor import WorkerSupervisor

log = logging.getLogger("samwhispers.gpu")


def find_nvidia_card() -> str | None:
    """Name of the first NVIDIA card that its driver can use for computing."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        cuda = ctypes.WinDLL("nvcuda.dll")  # comes with the driver
        count = ctypes.c_int()
        if cuda.cuInit(0) or cuda.cuDeviceGetCount(ctypes.byref(count)) or not count.value:
            return None
        name = ctypes.create_string_buffer(256)
        cuda.cuDeviceGetName(name, 256, 0)
        return name.value.decode("utf-8", errors="replace") or "NVIDIA card"
    except OSError:
        return None


def unpack_engine(archive: Path, folder: Path) -> None:
    """Unpack the files of the archive's one folder straight into ``folder``.

    Taking names only (no folders) means nothing can land anywhere else.
    """
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            name = PurePosixPath(info.filename.replace("\\", "/")).name
            if info.is_dir() or not name.lower().endswith((".dll", ".exe")):
                continue
            with z.open(info) as src, open(folder / name, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)


def _rename(folder: Path, final: Path) -> None:
    """Rename, waiting for an antivirus that is still reading the new files."""
    for attempt in range(20):
        try:
            folder.rename(final)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.5)


class GpuSupport:
    def __init__(self, supervisor: WorkerSupervisor, config_path: str | Path | None) -> None:
        self._supervisor = supervisor
        self._config_path = config_path
        self._lock = threading.Lock()
        self._card: str | None = None
        self._looked = False
        self._state: dict[str, Any] = {
            "step": "", "downloaded": 0, "total": NVIDIA_ARCHIVE.size, "error": None,
        }
        if launch.is_installed():  # closed in the middle of a download, maybe
            for part in nvidia_folders().glob("*.part"):
                part.unlink(missing_ok=True)
            shutil.rmtree(nvidia_folders() / "unpacking", ignore_errors=True)

    def _set(self, **fields: Any) -> None:
        with self._lock:
            self._state.update(fields)

    def status(self) -> dict[str, Any]:
        with self._lock:
            state = dict(self._state)
        if not self._looked and launch.is_installed():
            self._card = find_nvidia_card()
            self._looked = True
        engine = installed_nvidia_engine()
        chosen = current_app_config(self._config_path).whisper.server_bin == NVIDIA
        return {
            **state,
            "available": launch.is_installed() and self._card is not None,
            "card": self._card,
            "download_size": NVIDIA_ARCHIVE.size,
            "disk_size": NVIDIA_ARCHIVE.unpacked,
            "installed": engine is not None,
            "outdated": engine is not None and engine != nvidia_engine(),
            "chosen": chosen,
            "in_use": chosen and self._supervisor.uses_gpu,
            "problem": self._supervisor.engine_problem,
        }

    def install(self) -> None:
        """Begin the download (raises if it can't)."""
        if not self.status()["available"]:
            raise ValueError("No NVIDIA card was found")
        with self._lock:
            if self._state["step"]:
                raise RuntimeError("The download is already running")
            self._state.update(step="downloading", downloaded=0, error=None)
        threading.Thread(target=self._run, daemon=True, name="gpu-setup").start()

    def _run(self) -> None:
        self._supervisor.downloading = True
        try:
            self._install()
        except Exception as exc:
            log.exception("Setting up NVIDIA support failed")
            self._set(error=str(exc) or type(exc).__name__)
        finally:
            self._supervisor.downloading = False
            self._set(step="")

    def _install(self) -> None:
        final = nvidia_engine().parent
        if not nvidia_engine().is_file():
            root = nvidia_folders()
            check_space(root, NVIDIA_ARCHIVE.size + NVIDIA_ARCHIVE.unpacked)
            archive = root / NVIDIA_ARCHIVE.filename
            fresh = root / "unpacking"
            try:
                fetch(
                    NVIDIA_ARCHIVE.url, archive, NVIDIA_ARCHIVE.sha256,
                    lambda done, _total: self._set(downloaded=done),
                )
                self._set(step="unpacking")
                shutil.rmtree(fresh, ignore_errors=True)
                fresh.mkdir()
                unpack_engine(archive, fresh)
                if final.exists():
                    shutil.rmtree(final)
                _rename(fresh, final)
            finally:
                archive.unlink(missing_ok=True)
                shutil.rmtree(fresh, ignore_errors=True)
        self._set(step="checking")
        while self._supervisor.busy:  # the restart below would cut a dictation short
            time.sleep(0.2)
        self._choose(NVIDIA)
        if self._supervisor.stopping:
            return  # the app is being closed; the next start finds out
        if not self._supervisor.uses_gpu:
            problem = self._supervisor.engine_problem or "The NVIDIA card could not be used."
            self._choose(BUILT_IN)
            raise RuntimeError(problem)
        for old in nvidia_folders().glob("cuda-*"):
            if old != final:
                shutil.rmtree(old, ignore_errors=True)

    def _choose(self, engine: str) -> None:
        config = load_config_dict(self._config_path)
        config["whisper"]["server_bin"] = engine
        save_config_dict(config, self._config_path)
        self._supervisor.apply_config_change(restart_whisper=True)
