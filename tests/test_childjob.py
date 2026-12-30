"""Tests for tying child processes to their parent."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from samwhispers.runtime import is_pid_alive


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_child_ends_when_parent_is_killed() -> None:
    """Killing the parent must not leave its child running in the background."""
    code = (
        "import subprocess, sys, time\n"
        "from samwhispers.childjob import tie_to_parent\n"
        "exe = getattr(sys, '_base_executable', sys.executable)\n"
        "p = subprocess.Popen([exe, '-c', 'import time; time.sleep(60)'],"
        " stdout=subprocess.DEVNULL)\n"
        "tie_to_parent(p)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    try:
        child_pid = int(parent.stdout.readline())
        assert is_pid_alive(child_pid)
    finally:
        parent.kill()
        parent.wait()
    deadline = time.monotonic() + 5
    while is_pid_alive(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not is_pid_alive(child_pid)
