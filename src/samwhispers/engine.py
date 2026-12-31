"""The speech engines of the installed app: the bundled one and the NVIDIA one.

Settings name them ("built-in", "nvidia") instead of storing a path, because the
bundle moves with each update and, on Linux, with each run.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from samwhispers import launch
from samwhispers.history import resolve_data_dir

BUILT_IN = "built-in"
NVIDIA = "nvidia"

# The whisper.cpp release every engine comes from. Changing it offers users of
# the NVIDIA engine a new download.
ENGINE_TAG = "b5907"
_RELEASE = f"https://github.com/ggml-org/whisper.cpp/releases/download/{ENGINE_TAG}"


@dataclass(frozen=True)
class EngineArchive:
    filename: str
    sha256: str
    size: int  # bytes to download
    unpacked: int = 0  # bytes on disk, roughly

    @property
    def url(self) -> str:
        return f"{_RELEASE}/{self.filename}"


# Bundled at build time, by platform
CPU_ARCHIVES = {
    "win32": EngineArchive(
        "whisper-bin-x64.zip",
        "ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b",
        8_400_000,
    ),
    "linux": EngineArchive(
        "whisper-bin-ubuntu-x64.tar.gz",
        "a6199027fe5b4239c84171d2bca4c0ff44ec86a515494d5a39b237b212d429bd",
        9_400_000,
    ),
}

# Downloaded on request
NVIDIA_ARCHIVE = EngineArchive(
    "whisper-bin-win-cuda-12.4.0-x64.zip",
    "34f872ce724ca1ff0a4afca481853e5ee74250f8cb22153e499f953562846039",
    735_000_000,
    unpacked=1_350_000_000,
)


def _binary(folder: Path) -> Path:
    return folder / ("whisper-server.exe" if sys.platform == "win32" else "whisper-server")


def built_in_engine() -> Path:
    return _binary(launch.bundle_dir() / "engine")


def nvidia_folders() -> Path:
    return resolve_data_dir() / "engines"


def nvidia_engine(tag: str = ENGINE_TAG) -> Path:
    return _binary(nvidia_folders() / f"cuda-{tag}")


def installed_nvidia_engine() -> Path | None:
    """The NVIDIA engine to use: this version's, else an older one still there."""
    current = nvidia_engine()
    if current.is_file():
        return current
    older = [_binary(p) for p in nvidia_folders().glob("cuda-*") if _binary(p).is_file()]
    return max(older, key=lambda p: p.stat().st_mtime, default=None)


def named_engine(value: str) -> Path | None:
    """Path of an engine named in the settings, or None if ``value`` is a path."""
    if value == BUILT_IN:
        return built_in_engine()
    if value == NVIDIA:
        return installed_nvidia_engine() or nvidia_engine()
    return None
