"""Checks that read differently on Windows, which has no mode bits, no Unix sockets and no SIGKILL."""

import os
import shlex
import signal
import socket
import stat
from pathlib import Path

from claude_mcp_call import system


def has_mode(path: Path, mode: int) -> bool:
    return system.WINDOWS or stat.S_IMODE(path.lstat().st_mode) == mode


def kill(pid: int) -> None:
    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))  # on Windows every signal of os.kill ends the process


def in_profile(folder: str, command: str) -> str:
    """How a hint names the profile folder in front of a command."""
    if system.WINDOWS:
        return f"$env:CLAUDE_CONFIG_DIR='{Path(folder)}'; {command}"
    return f"CLAUDE_CONFIG_DIR={shlex.quote(folder)} {command}"


class Listener:
    """A daemon's end of the channel, for tests that play a daemon."""

    def __init__(self, path: Path):
        self.socket, self.key = system.listen(path)

    def accept(self) -> socket.socket:
        while True:
            conn, _ = self.socket.accept()
            if system.admit(conn, self.key):
                return conn
            conn.close()
