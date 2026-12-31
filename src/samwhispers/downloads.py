"""Fetch a large file, checking its size and SHA256 before anyone uses it."""

from __future__ import annotations

import hashlib
import shutil
from collections.abc import Callable
from pathlib import Path

import httpx

_CHUNK = 1 << 20
_MARGIN = 200_000_000  # leave the disk some room


class NotEnoughSpace(RuntimeError):
    pass


def check_space(folder: Path, needed: int) -> None:
    """Raise if the disk that holds ``folder`` can't take ``needed`` more bytes."""
    folder.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(folder).free
    if free < needed + _MARGIN:
        raise NotEnoughSpace(
            f"Not enough disk space: {(needed + _MARGIN) / 1e9:.1f} GB needed, "
            f"{free / 1e9:.1f} GB free."
        )


def fetch(url: str, dest: Path, sha256: str, on_progress: Callable[[int, int], None]) -> None:
    """Download ``url`` to ``dest``; nothing is left there if it is incomplete or wrong."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    timeout = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout) as client:
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                total = int(resp.headers.get("content-length", 0))
                done = 0
                with open(part, "wb") as f:
                    for chunk in resp.iter_bytes(_CHUNK):
                        f.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        on_progress(done, total)
        if digest.hexdigest() != sha256:
            raise RuntimeError(f"{dest.name} did not arrive intact. Try downloading it again.")
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)
