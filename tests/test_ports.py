"""Tests for finding a free port."""

from __future__ import annotations

import socket

import pytest

from samwhispers.ports import free_port, is_free


def test_taken_port_is_replaced_and_released_port_is_reused() -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        assert not is_free(port)
        assert free_port(port) != port
        with socket.create_connection(("127.0.0.1", port)):
            other.accept()[0].close()
    assert free_port(port) == port


def test_port_taken_on_the_ipv6_address_only_is_not_free() -> None:
    """Where whisper-server listens on Windows when told "localhost"."""
    with socket.socket(socket.AF_INET6) as other:
        try:
            other.bind(("::1", 0))
        except OSError:
            pytest.skip("no IPv6 on this computer")
        other.listen()
        assert not is_free(other.getsockname()[1])
