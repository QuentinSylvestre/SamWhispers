"""Find a local port that nothing else uses."""

from __future__ import annotations

import errno
import socket
import sys

# "localhost" means either one: on Windows whisper-server listens on ::1 only
_LOCAL = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))


def is_free(port: int) -> bool:
    """Whether we could listen on ``port`` of this computer."""
    return all(_is_free(family, address, port) for family, address in _LOCAL)


def _is_free(family: socket.AddressFamily, address: str, port: int) -> bool:
    try:
        probe = socket.socket(family)
    except OSError:
        return True  # no IPv6 here, so nothing uses it
    with probe:
        probe.settimeout(0.3)
        if probe.connect_ex((address, port)) == 0:
            return False  # something answers there
    with socket.socket(family) as probe:
        if sys.platform != "win32":
            # A port closed a moment ago (restart) counts as free, as on Windows
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((address, port))
        except OSError as exc:
            return exc.errno == errno.EADDRNOTAVAIL  # IPv6 is turned off
    return True


def free_port(preferred: int) -> int:
    """``preferred`` if it is free, else one of the next ones, else any."""
    for port in range(preferred, min(preferred + 20, 65536)):
        if is_free(port):
            return port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])
