"""Helpers for tests that run L4, L3 or the worker as real processes."""

import socket
import threading

import yaml

TIMEOUT = 20


def write_config(folder, url, dim=4, **more):
    path = folder / "server.yaml"
    path.write_text(yaml.safe_dump(
        {"storage_url": url, "embedding": {"provider": "hash", "dim": dim}, **more}))
    return path


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def read_until(child, text):
    """The lines of stderr up to the one holding text."""
    lines = []
    silent = threading.Timer(TIMEOUT, child.kill)  # ends a readline that would never return
    silent.start()
    try:
        while line := child.stderr.readline():
            lines.append(line)
            if text in line:
                return "".join(lines)
    finally:
        silent.cancel()
    raise AssertionError(f"the process ended without {text!r}:\n{''.join(lines)}")
