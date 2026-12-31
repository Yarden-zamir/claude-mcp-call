"""Everything that differs between Unix and Windows: locks, private folders, the daemon's channel, process groups.

The daemon's channel is a `0600` Unix socket. Python has none on Windows, so there the file at the socket path holds
a loopback port and a random key. Client and daemon both prove that they know the key before the first request:
only this user can read the file, and a program that takes over the port of a dead daemon cannot answer for it.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

WINDOWS = sys.platform == "win32"
HANDSHAKE_SECONDS = 5.0


def quote(word: str, *, always: bool = False) -> str:
    """The word as the user's shell reads it: a POSIX shell, or PowerShell on Windows."""
    if not WINDOWS:
        return shlex.quote(word)
    if not always and re.fullmatch(r"[\w./:\\+=-]+", word):
        return word
    return "'" + word.replace("'", "''") + "'"


def split_words(command: str) -> list[str]:
    """Shell words. On Windows a backslash separates folders and escapes nothing."""
    words = shlex.shlex(command, posix=True, punctuation_chars=False)
    words.whitespace_split = True
    words.commenters = ""
    if WINDOWS:
        words.escape = ""
    return list(words)


def remove(path: Path) -> None:
    """Delete a file. Windows refuses while a client reads it, which takes a moment, so try again there."""
    for _ in range(50 if WINDOWS else 0):
        try:
            os.unlink(path)
        except PermissionError:
            time.sleep(0.02)
        else:
            return
    os.unlink(path)


def drop_connection(sock: socket.socket) -> None:
    """Close a connection that another thread may be reading. On Unix the shutdown wakes that thread. On Windows only
    closing the handle does, and `close` puts that off while the thread holds a file on the socket."""
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        if WINDOWS:
            socket.close(sock.detach())
        else:
            sock.close()

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    LOCK_OFFSET = 1 << 30  # Windows locks are mandatory: lock a byte far behind the content, so others can read it

    def try_lock(fd: int, *, shared: bool = False) -> None:
        """Lock the file or raise BlockingIOError. `shared` is exclusive here: Windows' C library has no other lock."""
        try:
            _at_lock_byte(fd, msvcrt.LK_NBLCK)
        except OSError as exc:
            raise BlockingIOError(*exc.args) from None

    def unlock(fd: int) -> None:
        _at_lock_byte(fd, msvcrt.LK_UNLCK)

    def _at_lock_byte(fd: int, mode: int) -> None:
        position = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, mode, 1)
        finally:
            os.lseek(fd, position, os.SEEK_SET)

    def is_exposed(path: Path, info: os.stat_result, mask: int) -> bool:
        """Whether others may enter (`mask` 0o077) or change (0o022) a folder. Windows has no such mode bits. Folders in
        the user's profile are closed to other users, and so is one that Python made with mode 0700."""
        own = [Path.home(), Path(tempfile.gettempdir())]
        return not any(path.resolve().is_relative_to(folder.resolve()) for folder in own)

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.OpenProcess.restype = _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    class _Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = (
            ("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("working_set", ctypes.c_size_t * 2),
            ("processes", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
            ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4),
        )

    EXTENDED_LIMITS, KILL_ON_CLOSE = 9, 0x2000
    SYNCHRONIZE, STILL_RUNNING, ACCESS_DENIED = 0x100000, 0x102, 5
    _jobs: dict[int, int] = {}  # pid of a group's first process -> its job
    _jobs_lock = threading.Lock()

    def pid_alive(pid: int) -> bool:
        handle = _kernel.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return ctypes.get_last_error() == ACCESS_DENIED
        try:
            return _kernel.WaitForSingleObject(handle, 0) == STILL_RUNNING
        finally:
            _kernel.CloseHandle(handle)

    def popen_group(command: Sequence[str], **options: Any) -> subprocess.Popen[Any]:
        """Start a program without a window, in a job: `end_group` ends everything that it started, and so does the end
        of this process. Known limit: a program it starts in its first moment, before the job exists, is not in it."""
        proc = subprocess.Popen(resolve_program(command), creationflags=subprocess.CREATE_NO_WINDOW, **options)
        job = _kernel.CreateJobObjectW(None, None)
        limits = _Limits(flags=KILL_ON_CLOSE)
        if not (job and _kernel.SetInformationJobObject(job, EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))
                and _kernel.AssignProcessToJobObject(job, int(getattr(proc, "_handle")))):  # noqa: B009 (unknown to ty on Unix)
            error = ctypes.WinError(ctypes.get_last_error())
            if job:
                _kernel.CloseHandle(job)
            if proc.poll() is None:
                proc.kill()
                raise error
            return proc  # it ended before it could join
        with _jobs_lock:
            _jobs[proc.pid] = job
        return proc

    def end_group(pid: int, *, force: bool) -> None:
        """End every process of the group. Windows has no polite signal for programs without a window."""
        with _jobs_lock:
            job = _jobs.pop(pid, None) if force else _jobs.get(pid)
        if job is not None:
            _kernel.TerminateJobObject(job, 1)
            if force:
                _kernel.CloseHandle(job)

    def popen_daemon(command: Sequence[str], **options: Any) -> subprocess.Popen[Any]:
        """Start a program that outlives this one: no window, and outside the caller's job where that job allows it."""
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            return subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
        except PermissionError:
            return subprocess.Popen(command, creationflags=flags, **options)

else:
    import fcntl

    def try_lock(fd: int, *, shared: bool = False) -> None:
        """Lock the file or raise BlockingIOError."""
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)

    def unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    def is_exposed(path: Path, info: os.stat_result, mask: int) -> bool:
        """Whether a folder is not ours, or its mode has a bit of `mask`."""
        return info.st_uid != os.getuid() or bool(info.st_mode & mask)

    def pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def popen_group(command: Sequence[str], **options: Any) -> subprocess.Popen[Any]:
        """Start a program in a new session: it and everything it starts are one process group for `end_group`."""
        return subprocess.Popen(command, start_new_session=True, **options)

    def end_group(pid: int, *, force: bool) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)

    def popen_daemon(command: Sequence[str], **options: Any) -> subprocess.Popen[Any]:
        return subprocess.Popen(command, start_new_session=True, **options)


def resolve_program(command: Sequence[str]) -> list[str]:
    """The command with its full program path, which Windows needs for `claude.cmd`."""
    return [shutil.which(command[0]) or command[0], *command[1:]]


# --- The daemon's channel ------------------------------------------------------------------------------


def is_channel(path: Path) -> bool:
    """Whether the file at a socket path is ours to replace. Raises FileNotFoundError when there is none."""
    mode = os.lstat(path).st_mode
    if not WINDOWS:
        return stat.S_ISSOCK(mode)
    return stat.S_ISREG(mode) and _read_channel(path) is not None


def _read_channel(path: Path) -> tuple[int, bytes] | None:
    try:
        data = json.loads(path.read_text())
        return int(data["cmcp_port"]), bytes.fromhex(data["key"])
    except FileNotFoundError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        return None


def listen(path: Path) -> tuple[socket.socket, bytes | None]:
    """Listen at `path`, for this user only. Returns the listener and the key that `admit` checks (Windows only)."""
    if not WINDOWS:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        listener.listen(128)
        return listener, None
    key = secrets.token_bytes(32)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        text = json.dumps({"cmcp_port": listener.getsockname()[1], "key": key.hex()})
        # Rename a full file into place: a client never reads half of it.
        temp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.new")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(text)
        os.replace(temp, path)
    except BaseException:
        listener.close()
        raise
    return listener, key


def connect(path: Path) -> socket.socket:
    """Connect to the daemon at `path`. FileNotFoundError or ConnectionRefusedError means that none is there."""
    if not WINDOWS:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(str(path))
        except BaseException:
            sock.close()
            raise
        return sock
    channel = _read_channel(path)
    if channel is None:
        raise ConnectionRefusedError(f"{path} names no daemon")
    port, key = channel
    sock = socket.create_connection(("127.0.0.1", port), timeout=HANDSHAKE_SECONDS)
    try:
        nonce = secrets.token_hex(16)
        sock.sendall(f"{nonce}\n".encode())
        proof, _, challenge = _line(sock).partition(" ")
        if not hmac.compare_digest(proof, _proof(key, "daemon", nonce)):
            raise ConnectionRefusedError(f"another program answers on the port in {path}")
        sock.sendall(f"{_proof(key, 'client', challenge)}\n".encode())
        sock.settimeout(None)
    except TimeoutError, ConnectionResetError, ConnectionAbortedError:
        sock.close()
        raise ConnectionRefusedError(f"the daemon at {path} did not answer") from None
    except BaseException:
        sock.close()
        raise
    return sock


def admit(conn: socket.socket, key: bytes | None) -> bool:
    """The daemon's side of `connect`: False for a caller that does not know the key."""
    if key is None:
        return True
    try:
        conn.settimeout(HANDSHAKE_SECONDS)
        challenge = secrets.token_hex(16)
        conn.sendall(f"{_proof(key, 'daemon', _line(conn))} {challenge}\n".encode())
        known = hmac.compare_digest(_line(conn), _proof(key, "client", challenge))
        conn.settimeout(None)
    except OSError, ValueError:
        return False
    return known


def _proof(key: bytes, side: str, nonce: str) -> str:
    return hmac.new(key, f"{side} {nonce}".encode(), hashlib.sha256).hexdigest()


def _line(sock: socket.socket) -> str:
    """One short line, read byte by byte so that nothing behind it is lost."""
    data = b""
    while not data.endswith(b"\n"):
        byte = sock.recv(1)
        if not byte or len(data) > 256:
            raise ConnectionResetError("no handshake")
        data += byte
    return data.decode("ascii", "replace").rstrip("\n")


# --- Starting the daemon -------------------------------------------------------------------------------


def wait_ready(proc: subprocess.Popen[Any], timeout: float, codes: Mapping[bytes, int]) -> int:
    """How a started daemon came up. On Unix its launcher exits with that result. On Windows there is no fork: the
    daemon itself writes one line to its stdout. Raises TimeoutExpired."""
    if not WINDOWS:
        return proc.wait(timeout=timeout)
    lines: list[bytes] = []
    stdout = proc.stdout
    assert stdout is not None
    reader = threading.Thread(target=lambda: lines.append(stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    if not lines:
        raise subprocess.TimeoutExpired(proc.args, timeout)
    stdout.close()
    return codes.get(lines[0].strip(), 1)
