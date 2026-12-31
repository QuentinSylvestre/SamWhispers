"""Build the installable SamWhispers for the system this runs on.

    python packaging/build.py --out dist

Needs ``pip install .[package]`` and Velopack's ``vpk`` tool, of the same version
as the ``velopack`` package (set VPK to the command to run if it isn't on PATH).
On Linux: also xclip and libportaudio2, which go into the package.

``--version`` and ``--broken`` make the packages that test_release.py updates
from; they change a copy of the source, not the source.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from samwhispers import __version__  # noqa: E402
from samwhispers.engine import CPU_ARCHIVES  # noqa: E402
from samwhispers.updates import PACK_ID  # noqa: E402

WINDOWS = sys.platform == "win32"
HIDDEN = (
    "samwhispers.webserver", "samwhispers.tray", "samwhispers.app", "samwhispers.overlay",
    "PIL._tkinter_finder",  # images in the overlay, on Linux
)


def _remove_read_only(remove: Callable[[str], None], path: str, _error: BaseException) -> None:
    os.chmod(path, stat.S_IRWXU)  # Windows keeps the flag on copied folders
    remove(path)


def copy_source(work: Path, version: str, broken: bool) -> Path:
    src = work / "src"
    shutil.copytree(
        ROOT / "src" / "samwhispers", src / "samwhispers",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    init = src / "samwhispers" / "__init__.py"
    init.write_text(
        init.read_text(encoding="utf-8").replace(f'"{__version__}"', f'"{version}"'),
        encoding="utf-8",
    )
    if broken:
        supervisor = src / "samwhispers" / "supervisor.py"
        text = supervisor.read_text(encoding="utf-8")
        supervisor.write_text(
            text.replace("\nimport collections\n", "\nraise RuntimeError('broken')\nimport collections\n"),
            encoding="utf-8",
        )
        assert "RuntimeError('broken')" in supervisor.read_text(encoding="utf-8")
    return src


def fetch_engine(work: Path, cache: Path) -> Path:
    """The whisper.cpp release pinned in engine.py: whisper-server and its libraries."""
    archive = CPU_ARCHIVES[sys.platform]
    path = cache / archive.filename
    if not path.is_file():
        cache.mkdir(parents=True, exist_ok=True)
        print(f"Downloading {archive.url}")
        urllib.request.urlretrieve(archive.url, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != archive.sha256:
        raise SystemExit(f"{path} is not the expected file (SHA256 {digest})")
    raw = work / "engine-archive"
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            z.extractall(raw)
    else:
        with tarfile.open(path) as t:
            t.extractall(raw, filter="data")
    engine = work / "engine"
    engine.mkdir()
    for file in raw.rglob("*"):
        wanted = (
            file.name.startswith("whisper-server")
            or re.match(r"(lib)?(whisper|ggml)[\w.-]*\.(dll|so)", file.name)
        )
        if wanted and not file.is_dir():
            shutil.copy2(file, engine / file.name, follow_symlinks=False)
    return engine


def bundle_xclip(folder: Path) -> None:
    """Ship xclip, which many desktops lack, with the libraries they may lack too."""
    folder.mkdir()
    program = shutil.which("xclip")
    if program is None:
        raise SystemExit("xclip is not installed")
    shutil.copy2(program, folder / "xclip.bin")
    listed = subprocess.run(["ldd", program], capture_output=True, text=True, check=True).stdout
    for name, path in re.findall(r"(\S+) => (/\S+)", listed):
        if re.match(r"lib(Xmu|Xt|SM|ICE|Xext|uuid|bsd|md)\.", name):
            shutil.copy2(path, folder / name)
    script = folder / "xclip"
    script.write_text(
        "#!/bin/sh\n"
        'here=$(dirname "$(readlink -f "$0")")\n'
        'LD_LIBRARY_PATH="$here" exec "$here/xclip.bin" "$@"\n'
    )
    script.chmod(0o755)


def requirements(name: str, seen: dict[str, importlib.metadata.Distribution]) -> None:
    from packaging.requirements import Requirement  # installed with PyInstaller

    key = re.sub(r"[-_.]+", "-", name).lower()
    if key in seen:
        return
    dist = importlib.metadata.distribution(name)
    seen[key] = dist
    for line in dist.requires or []:
        req = Requirement(line)
        if req.marker is None or req.marker.evaluate({"extra": ""}):
            requirements(req.name, seen)


def write_notices(path: Path) -> None:
    dists: dict[str, importlib.metadata.Distribution] = {}
    for name in ("samwhispers", "velopack"):
        requirements(name, dists)
    del dists["samwhispers"]
    parts = [
        "SamWhispers is under the MIT license (see LICENSE). It includes the programs and\n"
        "libraries below, each under its own license.\n\n"
        "pynput and pystray are under the GNU LGPL version 3. SamWhispers is open source,\n"
        "so you can rebuild it with your own version of them:\n"
        "https://github.com/QuentinSylvestre/SamWhispers (packaging/build.py).",
        "whisper.cpp\nhttps://github.com/ggml-org/whisper.cpp\n\n"
        + (ROOT / "packaging" / "whisper.cpp-LICENSE.txt").read_text(encoding="utf-8"),
    ]
    base = Path(sys.base_prefix)
    python_license = next(
        (p for p in (base / "LICENSE.txt", *base.glob("lib/python3*/LICENSE.txt")) if p.is_file()),
        None,
    )
    parts.append(
        f"Python {sys.version.split()[0]}\nhttps://www.python.org\n\n"
        + (python_license.read_text(encoding="utf-8") if python_license
           else "Python Software Foundation License: https://docs.python.org/3/license.html")
    )
    parts.append(
        "PortAudio\nhttps://www.portaudio.com\nLicense: MIT (https://www.portaudio.com/license.html)\n"
        "Copyright (c) 1999-2006 Ross Bencina and Phil Burk"
    )
    parts.append("Tcl/Tk\nhttps://www.tcl-lang.org\nLicense: https://www.tcl-lang.org/software/tcltk/license.html")
    if not WINDOWS:
        parts.append(
            "xclip\nGNU GPL version 2 or later, run as a separate program.\n"
            "Source: https://github.com/astrand/xclip"
        )
    for dist in sorted(dists.values(), key=lambda d: d.metadata["Name"].lower()):
        meta = dist.metadata
        home = meta.get("Home-page") or ", ".join(meta.get_all("Project-URL") or [])
        texts = [
            Path(str(f.locate())).read_text(encoding="utf-8", errors="replace")
            for f in dist.files or []
            if re.match(r"(LICEN[CS]E|COPYING|NOTICE)", f.name, re.I) and "dist-info" in str(f)
        ]
        kind = meta.get("License-Expression") or meta.get("License") or "; ".join(
            c for c in meta.get_all("Classifier") or [] if c.startswith("License")
        )
        if not texts and not kind:
            raise SystemExit(f"No license found for {meta['Name']}")
        parts.append(
            f"{meta['Name']} {dist.version}\n{home}\nLicense: {kind.splitlines()[0] if kind else 'below'}"
            + "".join(f"\n\n{t}" for t in texts)
        )
    path.write_text(("\n\n" + "=" * 80 + "\n\n").join(parts) + "\n", encoding="utf-8")


def run_pyinstaller(src: Path, work: Path) -> Path:
    icon = src / "samwhispers" / "assets" / "app" / "windows" / "SamWhispers.ico"
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
        "--onedir", "--windowed", "--name", "SamWhispers",
        "--paths", str(src), "--distpath", str(work / "app"),
        "--workpath", str(work / "pyinstaller"), "--specpath", str(work),
        "--icon", str(icon),
    ]
    cmd += ["--collect-submodules", "uvicorn"]
    # Named one by one: PyInstaller finds them by importing the package, which fails
    # without a display (as in the release workflow) and leaves them out
    system = "win32" if WINDOWS else "xorg"
    backends = [f"pynput.keyboard._{system}", f"pynput.mouse._{system}", f"pystray._{system}"]
    for module in [*HIDDEN, *backends]:
        cmd += ["--hidden-import", module]
    for folder in ("web", "assets"):
        cmd += ["--add-data", f"{src / 'samwhispers' / folder}{os.pathsep}samwhispers/{folder}"]
    subprocess.run([*cmd, str(ROOT / "packaging" / "app.py")], check=True, cwd=work)
    return work / "app" / "SamWhispers"


def run_vpk(app: Path, out: Path, version: str, notes: Path | None) -> None:
    vpk = shlex.split(os.environ.get("VPK", "vpk"), posix=True)
    assets = app / "_internal" / "samwhispers" / "assets" / "app"
    cmd = [
        *vpk, "pack", "--packId", PACK_ID, "--packVersion", version, "--packDir", str(app),
        "--packTitle", "SamWhispers", "--packAuthors", "Quentin Sylvestre",
        "--mainExe", "SamWhispers.exe" if WINDOWS else "SamWhispers", "--outputDir", str(out),
        "--icon",
        str(assets / ("windows/SamWhispers.ico" if WINDOWS else "png/samwhispers-app-icon-256.png")),
    ]
    if notes:
        cmd += ["--releaseNotes", str(notes)]
    if WINDOWS:
        cmd += ["--shortcuts", "StartMenuRoot"]
        # To sign the app: pass signtool's options here, for example from a secret.
        # vpk signs the program, its libraries and the installer.
        if os.environ.get("SIGN_PARAMS"):
            cmd += ["--signParams", os.environ["SIGN_PARAMS"]]
    subprocess.run(cmd, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="folder for the packages")
    parser.add_argument("--work", type=Path, default=ROOT / "build" / "packaging")
    parser.add_argument("--cache", type=Path, default=ROOT / "build" / "downloads")
    parser.add_argument("--version", default=__version__)
    parser.add_argument("--broken", action="store_true", help="make a version that can't start")
    parser.add_argument("--notes", type=Path, help="release notes (Markdown)")
    args = parser.parse_args()

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = args.work.resolve() / args.version
    if work.exists():
        shutil.rmtree(work, onexc=_remove_read_only)
    work.mkdir(parents=True)

    app = run_pyinstaller(copy_source(work, args.version, args.broken), work)
    internal = app / "_internal"
    shutil.copytree(fetch_engine(work, args.cache.resolve()), internal / "engine", symlinks=True)
    if not WINDOWS:
        bundle_xclip(internal / "bin")
        # ALSA loads plug-ins (PulseAudio, PipeWire) from a folder that differs between
        # distributions, so only the system's own copy finds them. Every desktop has it.
        (internal / "libasound.so.2").unlink()
    shutil.copy2(ROOT / "LICENSE", app / "LICENSE.txt")
    write_notices(app / "THIRD-PARTY-NOTICES.txt")
    run_vpk(app, out, args.version, args.notes.resolve() if args.notes else None)


if __name__ == "__main__":
    main()
