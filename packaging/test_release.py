"""Install, update and use real packages, away from the user's own data.

    python packaging/test_release.py --old dist/old --new dist/new --broken dist/broken

Checks that a fresh install sets itself up and turns a recording (of
John F. Kennedy, public domain) into text, that an update installs on request and at the next start, that a version
which can't start is replaced by a newer one, and (Windows) that uninstalling
keeps the user's files. Each folder holds what build.py wrote for one version.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from samwhispers.updates import PACK_ID  # noqa: E402

WINDOWS = sys.platform == "win32"


def version_in(folder: Path) -> str:
    name = next(folder.glob("*-full.nupkg")).name
    match = re.search(r"-(\d+\.\d+\.\d+)-", name)
    assert match, name
    return match[1]


class Copy:
    """One installed copy with its own data folder."""

    def __init__(self, base: Path, name: str, packages: Path) -> None:
        self.dir = base / name
        self.data = self.dir / "data" / "samwhispers"
        self.app_dir = self.dir / "app"
        self.feed = self.dir / "feed"
        shutil.copytree(packages, self.feed)
        self.env = {
            **os.environ,
            "LOCALAPPDATA": str(self.dir / "data"), "XDG_DATA_HOME": str(self.dir / "data"),
            "APPDATA": str(self.dir / "roaming"), "XDG_CONFIG_HOME": str(self.dir / "roaming"),
            "SAMWHISPERS_UPDATE_SOURCE": str(self.feed),
        }
        self.url = ""
        self.process: subprocess.Popen[bytes] | None = None
        if WINDOWS:
            subprocess.run(
                [next(packages.glob("*Setup.exe")), "--silent", "--installto", self.app_dir],
                check=True, env=self.env, timeout=120,
            )
            self.program = self.app_dir / "current" / "SamWhispers.exe"
        else:
            # Velopack keeps downloaded updates here for every copy of this user, and
            # installs them at the next start: also in a "fresh" copy
            shutil.rmtree(f"/var/tmp/velopack/{PACK_ID}", ignore_errors=True)
            self.app_dir.mkdir(parents=True)
            self.program = self.app_dir / "SamWhispers.AppImage"
            shutil.copy2(next(packages.glob("*.AppImage")), self.program)
            self.program.chmod(0o755)

    def offer(self, packages: Path) -> None:
        """Make another version available."""
        shutil.rmtree(self.feed)
        shutil.copytree(packages, self.feed)

    def start(self) -> None:
        self.process = subprocess.Popen(
            [self.program, "--foreground"], env=self.env, cwd=self.dir,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def log(self) -> str:
        path = self.data / "samwhispers.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

    def api(self, path: str, body: dict[str, Any] | None = None, method: str = "") -> Any:
        headers = {"Content-Type": "application/json"}
        if body is not None:
            page = urllib.request.urlopen(self.url, timeout=5).read().decode()
            token = re.search(r'csrfToken:\s*"([^"]+)"', page)
            assert token, "no token in the page"
            headers["X-SamWhispers-CSRF"] = token[1]
        request = urllib.request.Request(
            self.url + path, headers=headers, method=method or ("GET" if body is None else "POST"),
            data=None if body is None else json.dumps(body).encode(),
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def wait(self, what: str, condition: Any, seconds: float = 60) -> Any:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                meta = json.loads((self.data / "runtime.json").read_text(encoding="utf-8"))
                self.url = f"http://127.0.0.1:{meta['web_port']}/"
                if result := condition():
                    return result
            except (OSError, ValueError, KeyError, urllib.error.URLError):
                pass
            time.sleep(0.3)
        raise AssertionError(f"Timed out waiting for {what}. Log:\n{self.log()[-5000:]}")

    def wait_version(self, version: str) -> None:
        self.wait(f"version {version}", lambda: self.api("api/about")["version"] == version, 90)

    def wait_state(self, state: str) -> None:
        self.wait(f"state {state}", lambda: self.api("api/status")["state"] == state, 120)

    def wait_ready(self, version: str) -> None:
        self.wait(
            f"update {version}",
            lambda: (u := self.api("api/updates"))["state"] == "ready" and u["available"] == version,
        )

    def quit(self) -> None:
        self.api("api/supervisor/shutdown", {})
        self.wait_gone()

    def wait_gone(self) -> None:
        deadline = time.monotonic() + 30
        while (self.data / "runtime.json").exists():
            assert time.monotonic() < deadline, "still running"
            time.sleep(0.2)
        time.sleep(1)  # runtime.json goes a little before the process

    def runs(self, role: str, library: str) -> bool:
        """Whether that part of the app is running with a library of the package (Linux)."""
        for maps in Path("/proc").glob("[0-9]*/maps"):
            try:
                command = (maps.parent / "cmdline").read_bytes().split(b"\0")
                if role.encode() in command and f"/_internal/{library}" in maps.read_text():
                    return True
            except OSError:
                pass  # ended, or someone else's
        return False

    def show_overlay(self) -> None:
        """Take the overlay through a dictation: it must keep working to the end."""
        overlay = subprocess.Popen(
            [self.program, "overlay"], env=self.env, stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        assert overlay.stdin and overlay.stderr
        time.sleep(3)
        for state in ("recording", "processing", "ready", "idle"):
            message = json.dumps({"state": state, "level": 0.5, "text": ""})
            try:
                overlay.stdin.write(message + "\n")
                overlay.stdin.flush()
            except OSError:
                break  # it has ended; its exit code says why
            time.sleep(0.5)
        with contextlib.suppress(OSError):
            overlay.stdin.close()
        code = overlay.wait(15)
        assert code == 0, f"the overlay failed: {overlay.stderr.read()}"

    def transcribe(self) -> str:
        """Send the sample to the packaged engine, as the worker does."""
        port = re.findall(r"whisper-server is ready on port (\d+)", self.log())[-1]
        boundary = uuid.uuid4().hex
        sound = (ROOT / "tests" / "fixtures" / "speech.wav").read_bytes()
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\ntext\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode() + sound + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(
            f"http://localhost:{port}/inference", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            return str(response.read().decode())


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    for name in ("old", "new", "broken"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--models", type=Path, help="folder with models, instead of downloading")
    parser.add_argument("--key", help="record key to use (when SamWhispers also runs normally)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder")
    args = parser.parse_args()
    old, new, broken = args.old.resolve(), args.new.resolve(), args.broken.resolve()
    old_version, new_version = version_in(old), version_in(new)
    base = Path(tempfile.mkdtemp(prefix="swrelease-"))
    copies: list[Copy] = []

    def install(name: str, packages: Path) -> Copy:
        copy = Copy(base, name, packages)
        copies.append(copy)
        if args.key:  # the settings a fresh install would write, with another key
            path = copy.data / "installed" / "config.toml"
            path.parent.mkdir(parents=True)
            model = json.dumps(str(copy.data / "models" / "ggml-base.bin"))
            path.write_text(
                f'[whisper]\nmanaged = true\nserver_bin = "built-in"\nmodel_path = {model}\n'
                f'[hotkey]\nkey = "{args.key}"\n', encoding="utf-8",
            )
        if args.models:
            (copy.data / "models").mkdir(parents=True)
            for model_name in ("ggml-base.en.bin", "ggml-silero-v6.2.0.bin"):
                shutil.copy2(args.models / model_name, copy.data / "models")
        return copy

    try:
        say(f"Fresh install of {old_version}")
        a = install("a", old)
        a.start()
        a.wait_version(old_version)
        assert a.api("api/setup")["needed"], "the welcome page is not shown"
        a.api("api/setup", {"quality": "fast", "english_only": True})
        a.wait("setup", lambda: a.api("api/setup").get("needed") is False, 600)
        a.wait_state("running")
        if sys.platform == "linux":
            # The build machine has PortAudio, most desktops don't
            a.wait("the audio library of the package", lambda: a.runs("worker", "libportaudio"))
            a.wait("the overlay", lambda: a.runs("overlay", "libtcl"))
        text = a.transcribe()
        say(f"The engine heard: {text.strip()!r}")
        assert "country" in text, "wrong text"
        a.show_overlay()

        say("Update when asked to")
        a.api("api/history/limit", {"max_entries": 7}, "PUT")
        with sqlite3.connect(a.data / "history.db") as db:
            db.execute(
                "INSERT INTO transcriptions (created_at, language, text, translated_text, "
                "duration_ms, cleanup_used) VALUES ('2026-01-01T00:00:00+00:00','en','kept',NULL,1,0)"
            )
        a.offer(new)
        a.api("api/updates/check", {})
        a.wait_ready(new_version)
        assert a.api("api/about")["version"] == old_version, "it updated by itself"
        a.api("api/updates/restart", {})
        a.wait_version(new_version)
        a.wait_state("running")
        assert a.api("api/history/limit") == {"max_entries": 7, "count": 1}, "history changed"
        assert "country" in a.transcribe(), "wrong text after the update"
        assert not (a.data / "installed" / "starting.json").exists(), "a good start looks failed"

        say("Restart from the page")
        before = a.api("api/status")["instance"]
        a.api("api/supervisor/restart", {})
        a.wait("restart", lambda: a.api("api/status")["instance"] != before)
        a.wait_state("running")

        if WINDOWS:
            say("Uninstall")
            a.api("api/autostart", {"enabled": True}, "PUT")
            entries = a.dir / "roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
            other = entries / "samwhispers.lnk"  # a source copy's
            other.write_bytes(b"x")
            assert (entries / "samwhispers-app.lnk").exists(), "no login entry"
            a.quit()
            subprocess.run(
                [a.app_dir / "Update.exe", "--uninstall", "--silent"], check=True, env=a.env, timeout=120
            )
            assert not a.program.exists(), "the program is still there"
            assert [p.name for p in entries.iterdir()] == [other.name], "wrong login entries"
            assert (a.data / "history.db").exists() and list((a.data / "models").iterdir())
        else:
            a.quit()

        say("Update ignored: installed at the next start")
        b = install("b", old)
        b.offer(new)
        b.start()
        b.wait_version(old_version)
        b.wait_ready(new_version)
        b.quit()
        b.start()
        b.wait_version(new_version)
        b.quit()

        say("Version that can't start")
        c = install("c", broken)
        c.start()
        deadline = time.monotonic() + 60
        while not (c.data / "installed" / "starting.json").exists():
            assert time.monotonic() < deadline, "the broken version did not even begin"
            time.sleep(0.3)
        time.sleep(5)
        assert not (c.data / "runtime.json").exists(), "the broken version works"
        subprocess_done(c)
        c.offer(new)
        c.start()
        c.wait_version(new_version)
        c.wait_state("setup needed")
        c.quit()
        say("All passed")
    finally:
        for copy in copies:
            stop(copy)
        if args.keep:
            print(base)
        else:
            shutil.rmtree(base, ignore_errors=True)


def subprocess_done(copy: Copy) -> None:
    """End a broken copy, which may be showing its error in a window."""
    assert copy.process is not None
    if copy.process.poll() is None:
        copy.process.kill()
    copy.process.wait()


def stop(copy: Copy) -> None:
    """End whatever this copy still runs, and nothing else."""
    if WINDOWS:
        subprocess.run(
            ["powershell", "-NoProfile", "-c",
             "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and "
             "$_.ExecutablePath.StartsWith($env:SW_DIR) } | ForEach-Object { "
             "Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
            env={**os.environ, "SW_DIR": str(copy.dir)}, check=False,
        )
        update = copy.app_dir / "Update.exe"
        if update.exists():
            subprocess.run([update, "--uninstall", "--silent"], env=copy.env, check=False, timeout=60)
    else:
        for environ in Path("/proc").glob("[0-9]*/environ"):
            try:
                if f"XDG_DATA_HOME={copy.dir}/data".encode() in environ.read_bytes():
                    os.kill(int(environ.parent.name), 15)
            except OSError:
                pass


if __name__ == "__main__":
    main()
