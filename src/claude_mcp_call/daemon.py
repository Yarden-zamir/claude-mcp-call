"""Layer 2: a shared, auto-started daemon that keeps Claude Code workers warm for every client.

`Hub` is the core and runs in any process: per-key burst pools of `Worker`s, cross-profile routing through the
`Registry`, opt-in read coalescing and a negative cache for dead servers. `DaemonServer` puts one `Hub` behind a
`0600` Unix socket (`$XDG_CACHE_HOME/claude-mcp-call/daemon.sock`, folder `0700`) that speaks newline-delimited
JSON-RPC 2.0. `DaemonConnection` is the client side: it starts the daemon on first use and recovers from a stale
socket or a crashed daemon.

Pools are keyed by (profile folder, chrome, cwd, built-in tools, deny list, extra MCP configs, claude command). A
pool keeps one warm idle worker. A request takes an idle worker; when every worker has been busy for
`burst_after` (0.5 s) it starts one more, up to `max_workers` (3). Requests from different clients never share a
turn; the calls of one request (`call_each`) run in parallel in one turn. Extra workers exit after `burst_idle`
(90 s) idle, the last one after `last_idle` (5 min). The daemon exits after `idle_exit` (10 min) with no worker and
no connection.
"""

import argparse
import base64
import contextlib
import fcntl
import hashlib
import importlib.metadata
import itertools
import json
import math
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple

from .config import Config, ConfigError, Profile, discover_profiles, load_config, resolve_profile
from .engine import (
    KEPT_PREFIXED_VARS,
    NESTED_SESSION_VARS,
    PRIVATE_VARS,
    RESOURCE_TOOLS,
    SCRUBBED_PREFIXES,
    Answer,
    Call,
    Image,
    ModelWasCalled,
    OfferChanged,
    ServerInfo,
    ToolFailed,
    ToolSpec,
    Worker,
    WorkerError,
    absolute_config_arg,
    private_dir,
    sanitize_name,
)
from .registry import Registry, RegistryError, ServerEntry

__all__ = [
    "Coalescer",
    "DaemonConnection",
    "DaemonError",
    "DaemonRunning",
    "DaemonServer",
    "Hub",
    "Mode",
    "NegativeCache",
    "Options",
    "Pool",
    "PoolSettings",
    "default_socket_path",
    "main",
    "stop_daemon",
]

PROTOCOL = 3  # 2: `exact` routing and `resolve`; 3: per-call `profile`
try:
    VERSION = importlib.metadata.version("claude-mcp-call")
except importlib.metadata.PackageNotFoundError:  # a source-folder install (Homebrew) writes VERSION beside the package
    try:
        VERSION = Path(__file__).with_name("VERSION").read_text().strip() or "0"
    except OSError:
        VERSION = "0"

IDLE_EXIT = 600.0
MAX_COALESCE_TTL = 300.0
MAX_LINE = 256 * 1024 * 1024
SUN_PATH_MAX = 103  # macOS allows 104 bytes including the NUL; Linux 108
DEAD_STATUSES = frozenset({"failed", "needs-auth"})


class DaemonError(RuntimeError):
    """The daemon could not be reached, or the connection broke before an answer arrived."""


class DaemonRunning(DaemonError):
    """Another daemon holds the lock for this socket."""


# --- Settings and request options ---------------------------------------------------------------------


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(env[name]) if env.get(name) else default
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class PoolSettings:
    """Pool and cache timings. The daemon reads overrides from CMCP_MAX_WORKERS, CMCP_BURST_AFTER,
    CMCP_BURST_IDLE, CMCP_WORKER_IDLE (last worker) and CMCP_NEGATIVE_TTL."""

    max_workers: int = 3
    burst_after: float = 0.5
    burst_idle: float = 90.0
    last_idle: float = 300.0
    negative_ttl: float = 900.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PoolSettings:
        source = os.environ if env is None else env
        default = cls()
        return cls(
            max_workers=max(1, int(_env_float(source, "CMCP_MAX_WORKERS", default.max_workers))),
            burst_after=_env_float(source, "CMCP_BURST_AFTER", default.burst_after),
            burst_idle=_env_float(source, "CMCP_BURST_IDLE", default.burst_idle),
            last_idle=_env_float(source, "CMCP_WORKER_IDLE", default.last_idle),
            negative_ttl=_env_float(source, "CMCP_NEGATIVE_TTL", default.negative_ttl),
        )

    @property
    def tick(self) -> float:
        return max(0.05, min(1.0, self.burst_idle / 4, self.last_idle / 4))


@dataclass(frozen=True, slots=True)
class Mode:
    """What makes two workers of one profile interchangeable."""

    chrome: bool = False
    cwd: str | None = None
    builtin_tools: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    mcp_config: tuple[str, ...] = ()
    claude: tuple[str, ...] = ("claude",)

    def describe(self) -> dict[str, object]:
        return {"chrome": self.chrome, "cwd": self.cwd, "builtin_tools": list(self.builtin_tools), "deny": list(self.deny),
                "mcp_config": len(self.mcp_config)}


def _path_like(spec: str) -> bool:
    return "/" in spec or spec.startswith((".", "~"))


def normalize_profile(profile: str | os.PathLike[str] | None) -> str | None:
    """A profile name as given; a path-like profile (`./p`, `~/.claude-work`, `/x`) made absolute in the caller's
    folder, so a daemon in another folder reads it the same way."""
    if profile is None:
        return None
    spec = os.fspath(profile)
    return str(Path(spec).expanduser().resolve()) if _path_like(spec) else spec


@dataclass(frozen=True, slots=True)
class Options:
    """One client's worker choice. `make` normalizes caller-relative paths, so a daemon in another folder reads
    them the same way."""

    mode: Mode = field(default_factory=Mode)
    profile: str | None = None
    timeout: float = 120.0
    connect_timeout: float = 30.0

    @classmethod
    def make(cls, *, profile: str | os.PathLike[str] | None = None, cwd: str | os.PathLike[str] | None = None,
             chrome: bool = False, builtin_tools: Iterable[str] = (), deny: Iterable[str] = (),
             mcp_config: Iterable[str | os.PathLike[str]] = (), claude: Sequence[str] = ("claude",),
             timeout: float = 120.0, connect_timeout: float = 30.0) -> Options:
        spec = normalize_profile(profile)
        mode = Mode(
            chrome=bool(chrome),
            cwd=str(Path(cwd).expanduser().resolve()) if cwd is not None else None,
            builtin_tools=tuple(sorted(set(builtin_tools))),
            deny=tuple(sorted(set(deny))),
            mcp_config=tuple(absolute_config_arg(p) for p in mcp_config),
            claude=tuple(claude),
        )
        return cls(mode, spec, float(timeout), float(connect_timeout))

    def to_json(self) -> dict[str, object]:
        m = self.mode
        return {"profile": self.profile, "chrome": m.chrome, "cwd": m.cwd, "builtin_tools": list(m.builtin_tools),
                "deny": list(m.deny), "mcp_config": list(m.mcp_config), "claude": list(m.claude),
                "timeout": self.timeout, "connect_timeout": self.connect_timeout}

    @classmethod
    def from_json(cls, data: object) -> Options:
        raw = _obj(data or {}, "options")
        profile = raw.get("profile")
        cwd = raw.get("cwd")
        mode = Mode(
            chrome=bool(raw.get("chrome", False)),
            cwd=_str(cwd, "options.cwd") if cwd is not None else None,
            builtin_tools=_strs(raw.get("builtin_tools", []), "options.builtin_tools"),
            deny=_strs(raw.get("deny", []), "options.deny"),
            mcp_config=_strs(raw.get("mcp_config", []), "options.mcp_config"),
            claude=_strs(raw.get("claude", ["claude"]), "options.claude") or ("claude",),
        )
        return cls(mode, _str(profile, "options.profile") if profile is not None else None,
                   _num(raw.get("timeout", 120.0), "options.timeout"), _num(raw.get("connect_timeout", 30.0), "options.connect_timeout"))


# --- JSON helpers -------------------------------------------------------------------------------------


def _obj(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    return {str(k): v for k, v in value.items()}


def _str(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where} must be a string")
    return value


def _strs(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list | tuple) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{where} must be a list of strings")
    return tuple(str(v) for v in value)


def _num(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{where} must be a number")
    return float(value)


def encode_call(call: Call) -> dict[str, object]:
    out: dict[str, object] = {"server": call.server, "tool": call.tool, "input": dict(call.input)}
    if call.profile is not None:
        out["profile"] = call.profile
    return out


def decode_call(data: object) -> Call:
    raw = _obj(data, "call")
    profile = raw.get("profile")
    return Call(_str(raw.get("server", ""), "call.server"), _str(raw.get("tool"), "call.tool"), _obj(raw.get("input", {}), "call.input"),
                _str(profile, "call.profile") if profile is not None else None)


def encode_outcome(outcome: Answer | ToolFailed) -> dict[str, object]:
    if isinstance(outcome, ToolFailed):
        return {"ok": False, "type": type(outcome).__name__, "reason": outcome.reason, "call": encode_call(outcome.call)}
    return {"ok": True, "text": str(outcome),
            "images": [{"media_type": i.media_type, "data": base64.b64encode(i.data).decode()} for i in outcome.images]}


def decode_outcome(data: object) -> Answer | ToolFailed:
    raw = _obj(data, "outcome")
    if raw.get("ok"):
        images = tuple(Image(_str(i.get("media_type"), "image.media_type"), base64.b64decode(_str(i.get("data"), "image.data")))
                       for i in (_obj(x, "image") for x in _list(raw.get("images", []), "images")))
        return Answer(_str(raw.get("text", ""), "text"), images)
    kind = OfferChanged if raw.get("type") == "OfferChanged" else ToolFailed
    return kind(decode_call(raw.get("call")), _str(raw.get("reason", ""), "reason"))


def _list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list")
    return list(value)


def encode_spec(spec: ToolSpec) -> dict[str, object]:
    return {"server": spec.server, "name": spec.name, "wire_name": spec.wire_name, "description": spec.description,
            "input_schema": dict(spec.input_schema), "read_only": spec.read_only}


def decode_spec(data: object) -> ToolSpec:
    raw = _obj(data, "spec")
    read_only = raw.get("read_only")
    return ToolSpec(_str(raw.get("server", ""), "server"), _str(raw.get("name"), "name"), _str(raw.get("wire_name", ""), "wire_name"),
                    _str(raw.get("description", ""), "description"), _obj(raw.get("input_schema", {}), "input_schema"),
                    read_only if isinstance(read_only, bool) else None)


def encode_entry(entry: ServerEntry) -> dict[str, object]:
    info = entry.info
    return {
        "slug": entry.slug, "diagnostic": entry.diagnostic,
        "profile": {"name": entry.profile.name, "path": str(entry.profile.path), "source": entry.profile.source},
        "info": {"name": info.name, "status": info.status, "source": info.source, "transport": info.transport,
                 "scope": info.scope, "error": info.error, "read_only_tools": sorted(info.read_only_tools),
                 "tool_names": sorted(info.tool_names), "tools_known": info.tools_known},
        "tools": [encode_spec(s) for s in entry.tools],
    }


def decode_entry(data: object) -> ServerEntry:
    raw = _obj(data, "entry")
    p = _obj(raw.get("profile"), "entry.profile")
    i = _obj(raw.get("info"), "entry.info")
    info = ServerInfo(
        name=_str(i.get("name"), "info.name"), status=_str(i.get("status", ""), "info.status"),
        source=_str(i.get("source", ""), "info.source"), transport=_str(i.get("transport", ""), "info.transport"),
        scope=_str(i.get("scope", ""), "info.scope"), error=_str(i.get("error", ""), "info.error"),
        read_only_tools=frozenset(_strs(i.get("read_only_tools", []), "info.read_only_tools")),
        tool_names=frozenset(_strs(i.get("tool_names", []), "info.tool_names")), tools_known=bool(i.get("tools_known")),
    )
    profile = Profile(_str(p.get("name"), "profile.name"), Path(_str(p.get("path"), "profile.path")),
                      _str(p.get("source", ""), "profile.source"))
    tools = tuple(decode_spec(s) for s in _list(raw.get("tools", []), "entry.tools"))
    return ServerEntry(profile, info, _str(raw.get("slug"), "entry.slug"), tools)


ERRORS: dict[str, type[Exception]] = {cls.__name__: cls for cls in (
    ModelWasCalled, WorkerError, RegistryError, ConfigError, DaemonError, TypeError, ValueError, LookupError)}


def raise_remote(error: Mapping[str, object]) -> None:
    """Raise the exception a daemon error response describes, as the same class where it is known."""
    data = error.get("data")
    kind = data.get("type") if isinstance(data, dict) else None
    message = str(error.get("message", "daemon error"))
    raise ERRORS.get(str(kind), DaemonError)(message)


# --- Coalescing and the negative cache ----------------------------------------------------------------


class Claim(NamedTuple):
    """`answer` for a fresh cached answer, else a future: `lead` says the caller must run the call and settle it."""

    answer: Answer | None
    future: Future[Answer | ToolFailed] | None
    lead: bool


class Coalescer:
    """In-flight and short-TTL coalescing of identical calls. A caller with `ttl > 0` gets a cached successful
    answer no older than `ttl`, joins an identical call already running, or leads a new one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[object, Future[Answer | ToolFailed]] = {}
        self._cache: dict[object, tuple[float, Answer]] = {}
        self.hits = 0
        self.joins = 0
        self.leads = 0

    def claim(self, key: object, ttl: float) -> Claim:
        now = time.monotonic()
        with self._lock:
            for stale in [k for k, (at, _) in self._cache.items() if now - at > MAX_COALESCE_TTL]:
                del self._cache[stale]
            cached = self._cache.get(key)
            if cached is not None and now - cached[0] <= min(ttl, MAX_COALESCE_TTL):
                self.hits += 1
                return Claim(cached[1], None, False)
            running = self._inflight.get(key)
            if running is not None:
                self.joins += 1
                return Claim(None, running, False)
            future: Future[Answer | ToolFailed] = Future()
            self._inflight[key] = future
            self.leads += 1
            return Claim(None, future, True)

    def settle(self, key: object, future: Future[Answer | ToolFailed], outcome: Answer | ToolFailed | None = None,
               error: BaseException | None = None) -> None:
        """Finish a led call. Only successful answers are cached; joiners get failures and errors too."""
        with self._lock:
            if self._inflight.get(key) is future:
                del self._inflight[key]
            if error is None and isinstance(outcome, Answer):
                self._cache[key] = (time.monotonic(), outcome)
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        elif outcome is not None:
            future.set_result(outcome)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"hits": self.hits, "joins": self.joins, "leads": self.leads, "cached": len(self._cache),
                    "inflight": len(self._inflight)}


type PoolKey = tuple[str, Mode]  # (resolved profile folder, mode)


class NegativeCache:
    """Servers a worker reported `failed` or `needs-auth`, per pool (profile folder and full mode, so the same name
    under another `claude` command, cwd or MCP config is unaffected). New workers of that pool deny them for `ttl`,
    so they boot without waiting on dead endpoints. The last report stays as the server's diagnostic until a worker
    started after the failure sees the server again, or the cache is replaced (refresh); `expired` says when it is
    worth checking again."""

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._lock = threading.Lock()
        # (pool, server) -> (end of the deny period, last dead report, when this failure was first seen)
        self._entries: dict[tuple[PoolKey, str], tuple[float, ServerInfo, float]] = {}

    def note(self, pool: PoolKey, infos: Iterable[ServerInfo], since: float) -> set[str]:
        """Record what a worker started at `since` (monotonic) reports, and return the servers it shows recovered.

        A dead report starts a deny period only when it is new: the server was not known dead, or the worker started
        after the last period ended (a recheck); repeated reports never extend it. A live report clears the entry
        only from a worker started after the failure was first seen: that is a recovery. A live report from an older
        worker (connected before the failure) changes nothing."""
        now = time.monotonic()
        recovered: set[str] = set()
        with self._lock:
            for info in infos:
                key = (pool, info.name)
                old = self._entries.get(key)
                if info.status in DEAD_STATUSES:
                    if old is None or since >= old[0]:
                        self._entries[key] = (now + self.ttl, info, now)
                    else:
                        self._entries[key] = (old[0], info, old[2])
                elif old is not None and info.status not in ("disabled", "pending") and since > old[2]:
                    del self._entries[key]
                    recovered.add(info.name)
        return recovered

    def denied(self, pool: PoolKey) -> tuple[str, ...]:
        now = time.monotonic()
        with self._lock:
            return tuple(sorted(name for (p, name), (until, _, _) in self._entries.items() if p == pool and until > now))

    def known(self, pool: PoolKey) -> dict[str, ServerInfo]:
        with self._lock:
            return {name: info for (p, name), (_, info, _) in self._entries.items() if p == pool}

    def expired(self, pool: PoolKey, name: str) -> bool:
        """True when `name` was reported dead in this pool and its deny period is over."""
        with self._lock:
            entry = self._entries.get((pool, name))
            return entry is not None and entry[0] <= time.monotonic()

    def rows(self) -> list[dict[str, object]]:
        now = time.monotonic()
        with self._lock:
            items = sorted(self._entries.items(), key=lambda kv: (kv[0][0][0], str(kv[0][0][1]), kv[0][1]))
            return [{"profile": pool[0], "cwd": pool[1].cwd, "server": name, "status": info.status,
                     "denied_for": round(max(0.0, until - now), 1)} for (pool, name), (until, info, _) in items]


# --- The burst pool -----------------------------------------------------------------------------------


def _fresh(exc: BaseException) -> BaseException:
    """A new exception like a stored one, so raising it again in many threads never grows a shared traceback."""
    if isinstance(exc, ModelWasCalled):
        return ModelWasCalled(str(exc))
    try:
        return type(exc)(*exc.args)
    except Exception:
        return WorkerError(str(exc))


class PoolRetired(DaemonError):
    """The pool was replaced by a refresh; take the current one."""


BURST_BACKOFF = 5.0


@dataclass(eq=False)
class Slot:
    """One pool place: a booting (worker None) or ready worker."""

    deny: tuple[str, ...]
    burst: bool
    worker: Worker | None = None
    busy: bool = False
    retire: bool = False
    created: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)
    seen: object = None  # the worker's offer and server view when its specs were last read
    specs: tuple[ToolSpec, ...] = ()  # this worker's own specs, published only with this worker's servers

    @property
    def booting(self) -> bool:
        return self.worker is None


class Pool:
    """Workers of one key. `acquire` hands out an idle worker (most recently used first, so extra ones age out),
    boots the first one, and starts one burst worker at a time when every worker stayed busy for `burst_after`.

    A `ModelWasCalled` from any of its workers (booting or calling) poisons the pool: every waiting and later
    `acquire` raises it, no worker is started again and idle workers close, until a refresh replaces the pool."""

    def __init__(self, profile: Profile, mode: Mode, options: Options, *, settings: PoolSettings,
                 base_deny: Iterable[str], negative: NegativeCache, generation: int, log: Callable[[str], None],
                 show_hidden: bool = False):
        self.profile = profile
        self.show_hidden = show_hidden
        self.mode = mode
        self.key: PoolKey = (str(profile.path), mode)
        self.generation = generation
        self.timeout = options.timeout
        self.connect_timeout = options.connect_timeout
        self.settings = settings
        self.base_deny: tuple[str, ...] = tuple(sorted(set(base_deny)))
        self.precedence_checked = False
        self.negative = negative
        self._log = log
        self._cv = threading.Condition()
        self._slots: list[Slot] = []
        self._failures = 0
        self._last_error: BaseException | None = None
        self._poison: str | None = None  # the evidence of a possible model call
        self._retired = False
        self.min_created = 0.0  # slots started before this are outdated (a recheck found a server back)
        self._closed = False
        self._burst_blocked_until = 0.0
        self._boots: set[threading.Thread] = set()
        self.spawned = 0

    def spawn_deny(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.base_deny) | set(self.negative.denied(self.key))))

    def acquire(self, *, newer_than: float = 0.0) -> Slot:
        """An idle worker for exclusive use. `newer_than` (a monotonic time) asks for a worker started after it:
        idle older ones are closed to make room, and a new one boots."""
        started = time.monotonic()
        doomed: list[Worker] = []
        try:
            with self._cv:
                failures = self._failures
                while True:
                    if self._closed:
                        raise WorkerError("the worker pool is closed")
                    if self._poison is not None:
                        raise ModelWasCalled(self._poison)
                    if self._retired:
                        raise PoolRetired("the worker pool was refreshed")
                    # Retiring slots are never handed out, but a busy or booting one still runs a process: every
                    # slot counts toward max_workers.
                    live = [s for s in self._slots if not s.retire]
                    fits = [s for s in live if s.created >= newer_than]
                    idle = [s for s in fits if s.worker is not None and not s.busy]
                    if idle:
                        slot = max(idle, key=lambda s: s.last_used)
                        slot.busy = True
                        return slot
                    if self._failures > failures and not fits and self._last_error is not None:
                        raise _fresh(self._last_error)
                    waited = time.monotonic() - started
                    # `--chrome` tab groups belong to one Claude Code session, so chrome pools stay single-worker.
                    max_workers = 1 if self.mode.chrome else self.settings.max_workers
                    room = max_workers - len(self._slots)
                    if not fits:
                        for slot in [s for s in live if s.worker is not None and not s.busy]:
                            if room > 0:
                                break
                            self._slots.remove(slot)
                            room += 1
                            if slot.worker is not None:
                                doomed.append(slot.worker)
                        if room > 0:
                            self._spawn(burst=bool(live))
                    elif (room > 0 and waited >= self.settings.burst_after
                          and not any(s.booting for s in live) and time.monotonic() >= self._burst_blocked_until):
                        self._spawn(burst=True)
                    self._cv.wait(self.settings.burst_after - waited if waited < self.settings.burst_after else 0.25)
        finally:
            for worker in doomed:
                worker.close()

    def _spawn(self, *, burst: bool) -> None:
        """Add a booting slot and its boot thread (called with the lock held). If the thread cannot start, the slot
        is rolled back and the failure reaches the waiters."""
        slot = Slot(self.spawn_deny(), burst)
        self._slots.append(slot)
        self.spawned += 1
        thread = threading.Thread(target=self._boot, args=(slot,), name="cmcp-boot", daemon=True)
        try:
            thread.start()
        except BaseException as exc:
            self._slots.remove(slot)
            self._failures += 1
            self._last_error = WorkerError(f"could not start a boot thread: {exc}")
            self._cv.notify_all()
            return
        self._boots.add(thread)

    def _boot(self, slot: Slot) -> None:
        try:
            self._boot_slot(slot)
        finally:
            with self._cv:
                self._boots.discard(threading.current_thread())
                self._cv.notify_all()

    def _cancelled(self, slot: Slot) -> bool:
        """With the lock held: True (and the slot removed) when the pool closed or the slot was retired."""
        if self._closed or self._poison is not None or slot.retire or slot not in self._slots:
            if slot in self._slots:
                self._slots.remove(slot)
            self._cv.notify_all()
            return True
        return False

    def _boot_slot(self, slot: Slot) -> None:
        mode = self.mode
        worker: Worker | None = None
        try:
            with self._cv:
                if self._cancelled(slot):
                    return
            worker = Worker(config_dir=self.profile.config_dir, cwd=mode.cwd, chrome=mode.chrome,
                            builtin_tools=mode.builtin_tools, deny=slot.deny, mcp_config=mode.mcp_config,
                            timeout=self.timeout, connect_timeout=self.connect_timeout, claude=mode.claude,
                            show_hidden=self.show_hidden)
            with self._cv:
                cancelled = self._cancelled(slot)
            if cancelled:
                worker.close()
                return
            worker.start()
        except BaseException as exc:
            # Construction and launch failures (a missing `claude`, an OSError) are WorkerErrors; model calls stay.
            error = exc if isinstance(exc, ModelWasCalled | WorkerError) else WorkerError(f"could not start Claude Code: {exc}")
            self._log(f"worker for profile {self.profile.name!r} failed to start: {error}")
            if worker is not None:
                with contextlib.suppress(Exception):
                    worker.close()
            if isinstance(error, ModelWasCalled):
                self.poison(error)
            with self._cv:
                if slot in self._slots:
                    self._slots.remove(slot)
                self._failures += 1
                self._last_error = error
                if slot.burst:
                    self._burst_blocked_until = time.monotonic() + BURST_BACKOFF
                self._cv.notify_all()
            return
        self._log(f"worker for profile {self.profile.name!r} ready in {worker.boot_seconds:.2f} s"
                  f"{' (burst)' if slot.burst else ''}, deny={list(slot.deny)}")
        discard = False
        with self._cv:
            if self._closed or self._poison is not None or slot.retire or slot not in self._slots:
                discard = True
                if slot in self._slots:
                    self._slots.remove(slot)
            else:
                slot.worker = worker
                slot.last_used = time.monotonic()
            self._cv.notify_all()
        if discard:
            worker.close()

    def poison(self, exc: ModelWasCalled) -> None:
        """Fail closed after a possible real model call: refuse every acquire and close idle workers."""
        doomed: list[Worker] = []
        with self._cv:
            if self._poison is None:
                self._poison = str(exc)
                self._log(f"pool of profile {self.profile.name!r} refuses work until refresh: {exc}")
            for slot in list(self._slots):
                slot.retire = True
                if slot.worker is not None and not slot.busy:
                    self._slots.remove(slot)
                    doomed.append(slot.worker)
            self._cv.notify_all()
        for worker in doomed:
            worker.close()

    @property
    def poisoned(self) -> ModelWasCalled | None:
        """A new ModelWasCalled for each caller (never one shared object whose traceback grows), or None."""
        with self._cv:
            return None if self._poison is None else ModelWasCalled(self._poison)

    def retire_older(self, than: float) -> list[Worker]:
        """Outdate every slot started before `than`: idle ones are removed (returned, for the caller to close),
        busy ones close when released, and none is handed out again."""
        doomed: list[Worker] = []
        with self._cv:
            self.min_created = max(self.min_created, than)
            for slot in list(self._slots):
                if slot.created < than:
                    slot.retire = True
                    if slot.worker is not None and not slot.busy:
                        self._slots.remove(slot)
                        doomed.append(slot.worker)
            self._cv.notify_all()
        return doomed

    def release(self, slot: Slot, *, retire: bool = False) -> None:
        """Give a worker back. A broken, dead or retired worker is closed instead."""
        doomed: Worker | None = None
        with self._cv:
            slot.busy = False
            slot.last_used = time.monotonic()
            slot.retire = slot.retire or retire
            worker = slot.worker
            if self._closed or slot.retire or worker is None or not worker.alive():
                if slot in self._slots:
                    self._slots.remove(slot)
                doomed = worker
            self._cv.notify_all()
        if doomed is not None:
            doomed.close()

    def reap(self, now: float | None = None) -> int:
        """Close dead workers, extra workers idle for `burst_idle` and the last one idle for `last_idle`."""
        now = time.monotonic() if now is None else now
        doomed: list[Worker] = []
        with self._cv:
            idle = sorted((s for s in self._slots if s.worker is not None and not s.busy), key=lambda s: s.last_used)
            for slot in idle:
                worker = slot.worker
                assert worker is not None
                limit = self.settings.burst_idle if len(self._slots) > 1 else self.settings.last_idle
                if not worker.alive() or now - slot.last_used >= limit:
                    self._slots.remove(slot)
                    doomed.append(worker)
            if doomed:
                self._cv.notify_all()
        for worker in doomed:
            worker.close()
        return len(doomed)

    def retire_all(self) -> None:
        """Refuse new work and close idle workers now; busy ones close when released, booting ones when ready."""
        doomed: list[Worker] = []
        with self._cv:
            self._retired = True
            for slot in list(self._slots):
                slot.retire = True
                if slot.worker is not None and not slot.busy:
                    self._slots.remove(slot)
                    doomed.append(slot.worker)
            self._cv.notify_all()
        for worker in doomed:
            worker.close()

    def close(self) -> None:
        """Close every worker. Boots not yet started are cancelled; boots in progress are drained (each closes its
        worker as soon as it notices), so no worker starts or lives after this returns."""
        with self._cv:
            self._closed = True
            workers = [s.worker for s in self._slots if s.worker is not None]
            self._slots.clear()
            boots = list(self._boots)
            self._cv.notify_all()
        for worker in workers:
            worker.close()
        for thread in boots:
            thread.join()

    def count(self) -> int:
        with self._cv:
            return len(self._slots)

    def describe(self) -> dict[str, object]:
        now = time.monotonic()
        with self._cv:
            workers = [{
                "state": "booting" if s.worker is None else str(s.worker.state), "busy": s.busy, "burst": s.burst,
                "retiring": s.retire, "idle_seconds": 0.0 if s.busy else round(now - s.last_used, 2), "deny": list(s.deny),
                **({} if s.worker is None else {"turns": s.worker.turns, "calls": s.worker.calls_made,
                                                "boot_seconds": round(s.worker.boot_seconds, 3)}),
            } for s in self._slots]
            poison = self._poison
        return {"profile": self.profile.name, "profile_dir": str(self.profile.path), **self.mode.describe(),
                "base_deny": list(self.base_deny), "spawned": self.spawned, "generation": self.generation,
                "poisoned": poison, "workers": workers}


# --- The hub ------------------------------------------------------------------------------------------


def _canonical(data: Mapping[str, object]) -> str:
    return json.dumps(dict(data), sort_keys=True, separators=(",", ":"))


def discovery_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment profile discovery reads: an inherited CLAUDE_CONFIG_DIR (a parent Claude Code session) never
    adds or picks a profile. Explicit profile names and paths still resolve."""
    return {k: v for k, v in (os.environ if base is None else base).items() if k != "CLAUDE_CONFIG_DIR"}


_discovery_env = discovery_env


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What one profile folder offers in one mode, published as a whole: servers and the matching tool specs."""

    infos: tuple[ServerInfo, ...]
    specs: tuple[ToolSpec, ...]


def _seen(worker: Worker) -> object:
    """A worker's offer and server view: when it changes, its specs must be published again."""
    return worker.conversation.snapshot_version(), tuple(worker.servers())


class Hub:
    """Pools, discovery, coalescing and the negative cache for every client of one process (the daemon, or a
    `Client(daemon=False)`). Thread-safe.

    Discovery is kept per resolved profile folder and mode, as immutable snapshots that each hold one worker's
    servers with that same worker's specs; every lookup builds its own `Registry` from them, so readers never see
    a half-updated table. A client without a profile routes only among the discovered and configured profiles plus
    the configured default, never to a folder another client pinned. A poisoned pool (possible model call) refuses
    discovery, cached and joined reads alike until `refresh`. `refresh` starts a new generation: pools, snapshots,
    the coalescer and the negative cache are replaced, and work still running in the old generation settles its
    own waiters without writing into the new one."""

    def __init__(self, *, config: Config | None = None, settings: PoolSettings | None = None,
                 log: Callable[[str], None] | None = None):
        self.settings = settings or PoolSettings()
        self._fixed_config = config
        self._log = log or (lambda _: None)
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._generation = 0
        self._pools: dict[PoolKey, Pool] = {}
        self._retiring: list[Pool] = []
        self._snapshots: dict[PoolKey, Snapshot] = {}
        self._discovered: dict[PoolKey, int] = {}  # -> generation
        self._discovery_locks: dict[PoolKey, threading.Lock] = {}
        self._profile_errors: dict[PoolKey, str] = {}
        self.negative = NegativeCache(self.settings.negative_ttl)
        self.coalescer = Coalescer()
        self.dispatched = 0
        self.requests = 0
        self.started = time.monotonic()
        self._config: Config | None = None
        self._config_error: str | None = None  # the message; every access raises a new ConfigError
        self._profiles: list[Profile] = []
        self._load()
        self._reaper = threading.Thread(target=self._reap_loop, name="cmcp-reaper", daemon=True)
        self._reaper.start()

    # -- configuration and profiles --

    def _load(self) -> None:
        try:
            config = self._fixed_config or load_config()
            self._config, self._config_error = config, None
            self._profiles = discover_profiles(config, _discovery_env())
        except ConfigError as exc:
            self._config, self._config_error, self._profiles = None, str(exc), []

    def config(self) -> Config:
        with self._lock:
            if self._config is None:
                raise ConfigError(self._config_error or "config not loaded")
            return self._config

    def _routing(self) -> tuple[list[Profile], Profile | None]:
        """The profiles an unpinned client may route to (discovered, configured, and the configured default even
        when it is a folder outside them), each with a unique name, and the default among them. A configured
        `default_profile` that does not resolve is an error, never a silent fallback."""
        config = self.config()
        profiles = list(self._profiles)
        try:
            default = resolve_profile(None, profiles, config)
        except ConfigError:
            if config.default_profile:
                raise
            return profiles, None
        same = next((p for p in profiles if p.path == default.path), None)
        if same is not None:
            return profiles, same
        if any(p.name == default.name for p in profiles):
            default = Profile(str(default.path), default.path, default.source)
        return [*profiles, default], default

    def _profile(self, spec: str | None) -> Profile:
        if spec is None:
            _, default = self._routing()
            if default is None:
                raise ConfigError("no default profile: ~/.claude does not exist; pass a profile or set default_profile")
            return default
        return resolve_profile(spec, self._profiles, self.config())

    def _pool(self, profile: Profile, options: Options) -> Pool:
        with self._lock:
            if self._closed.is_set():
                raise DaemonError("the hub is closed")
            key: PoolKey = (str(profile.path), options.mode)
            pool = self._pools.get(key)
            if pool is None:
                pool = Pool(profile, options.mode, options, settings=self.settings,
                            base_deny={*options.mode.deny, *self.config().deny}, negative=self.negative,
                            generation=self._generation, log=self._log, show_hidden=self.config().show_hidden)
                self._pools[key] = pool
            return pool

    def _check_poison(self, profiles: Iterable[Profile], mode: Mode) -> None:
        """Raise when the pool of any of these profiles is poisoned: its snapshots, cache and in-flight reads are
        no longer served."""
        with self._lock:
            pools = [self._pools.get((str(p.path), mode)) for p in profiles]
        for pool in pools:
            error = pool.poisoned if pool is not None else None
            if error is not None:
                raise error

    # -- snapshots --

    def _view(self, mode: Mode, profiles: Sequence[Profile]) -> Registry:
        """A private registry over the snapshots of `profiles` (their names are unique within the list). Routing and
        listing use one view per profile, so a profile's slugs never depend on which other profiles were started."""
        with self._lock:
            snaps = [(p, self._snapshots.get((str(p.path), mode))) for p in profiles]
            config = self.config()
        registry = Registry(replace(config, default_profile=None))
        for profile, snap in snaps:
            if snap is not None:
                registry.add(profile, snap.infos, snap.specs)
        return registry

    def _read(self, slot: Slot, *, force: bool = False) -> list[ServerInfo]:
        """A worker's servers, refreshing that worker's own specs when its offer or server view changed."""
        worker = slot.worker
        assert worker is not None
        seen = _seen(worker)
        if force or seen != slot.seen:
            slot.specs = tuple(worker.tool_specs())  # may re-read mcp_status
            seen = _seen(worker)
        slot.seen = seen
        return worker.servers()

    def _record(self, pool: Pool, slot: Slot, infos: Sequence[ServerInfo]) -> None:
        """Publish one worker's complete view: its servers with its own specs. Servers it denied because they were
        dead keep their last diagnostic. Writes of an older generation or an outdated worker are dropped."""
        doomed: list[Worker] = []
        with self._lock:
            if pool.generation != self._generation or slot.created < pool.min_created:
                return
            if pool.negative.note(pool.key, infos, slot.created):
                # A worker started after a failure sees the server again: every older worker (which denies it or saw
                # it dead) is outdated, and its late reports can no longer bring the failure back.
                doomed = pool.retire_older(slot.created)
            observed = {i.name: i for i in infos}
            for name, info in pool.negative.known(pool.key).items():
                if name in slot.deny and (name not in observed or observed[name].status == "disabled"):
                    observed[name] = info
            self._snapshots[pool.key] = Snapshot(tuple(observed.values()), slot.specs)
        for worker in doomed:
            worker.close()

    def _publish(self, pool: Pool, slot: Slot, *, force: bool = False) -> None:
        self._record(pool, slot, self._read(slot, force=force))

    # -- discovery and routing --

    def _discover(self, profiles: Sequence[Profile], options: Options, *, strict: bool) -> None:
        """Make sure each profile has a snapshot in this mode. A profile that fails to start is an error when
        `strict` or when no profile in `profiles` could be discovered, else noted as that profile's diagnostic.
        ModelWasCalled (also a poisoned pool) and unexpected failures always propagate, after every thread ended."""
        mode = options.mode
        self._check_poison(profiles, mode)
        with self._lock:
            todo = [p for p in profiles if self._discovered.get((str(p.path), mode)) != self._generation]
        if not todo:
            return
        errors: list[BaseException] = []
        failed: list[BaseException] = []

        def run(profile: Profile) -> None:
            try:
                self._discover_one(profile, options)
            except ModelWasCalled as exc:
                errors.append(exc)
            except WorkerError as exc:
                with self._lock:
                    self._profile_errors[(str(profile.path), mode)] = str(exc)
                (errors if strict else failed).append(exc)
            except BaseException as exc:
                with self._lock:
                    self._profile_errors[(str(profile.path), mode)] = str(exc)
                errors.append(exc)

        if len(todo) == 1:
            run(todo[0])
        else:
            threads = [threading.Thread(target=run, args=(p,), daemon=True) for p in todo]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        model = [e for e in errors if isinstance(e, ModelWasCalled)]
        if model or errors:
            raise (model or errors)[0]
        if failed:
            with self._lock:
                any_up = any(self._discovered.get((str(p.path), mode)) == self._generation for p in profiles)
            if not any_up:
                raise failed[0]

    def _discover_one(self, profile: Profile, options: Options, *, recheck: str | None = None) -> None:
        """Discover one profile folder. With `recheck` (a server whose failure report expired), discover again on a
        newly started worker while that is still needed."""
        key: PoolKey = (str(profile.path), options.mode)
        with self._lock:
            lock = self._discovery_locks.setdefault(key, threading.Lock())
        with lock:
            for _ in range(3):
                with self._lock:
                    generation = self._generation
                    done = self._discovered.get(key) == generation
                if done and (recheck is None or not self.negative.expired(key, recheck)):
                    return
                pool = self._pool(profile, options)
                try:
                    self._observe(pool, newer_than=time.monotonic() if done and recheck is not None else 0.0)
                except PoolRetired:
                    continue
                with self._lock:
                    if self._generation == generation:
                        self._discovered[key] = generation
                        self._profile_errors.pop(key, None)
                        return
            raise WorkerError(f"profile {profile.name!r} could not be discovered: the hub kept refreshing")

    def _observe(self, pool: Pool, *, newer_than: float = 0.0) -> None:
        while True:
            slot = pool.acquire(newer_than=newer_than)
            try:
                self._publish(pool, slot, force=True)
            except ModelWasCalled as exc:
                pool.poison(exc)
                pool.release(slot)
                raise
            except BaseException:
                pool.release(slot)
                raise
            # Claude Code hides a plugin when a claude.ai connector duplicates it: deny that connector once and
            # restart, so the pool offers the plugin. Servers outside the config's `servers` go the same way, so
            # later workers do not start them.
            duplicates = set(self._view(pool.mode, [pool.profile]).denies(pool.profile)) - set(pool.base_deny)
            if duplicates and not pool.precedence_checked:
                pool.precedence_checked = True
                pool.base_deny = tuple(sorted(set(pool.base_deny) | duplicates))
                self._log(f"profile {pool.profile.name!r}: denying {sorted(duplicates)} (duplicates, or outside `servers`) and restarting")
                pool.release(slot, retire=True)
                continue
            pool.precedence_checked = True
            pool.release(slot)
            return

    def _settle(self, profile: Profile, options: Options, name: str) -> None:
        """Give a pending server another bounded chance to connect on a worker, then publish what it sees."""
        pool = self._pool(profile, options)
        slot = pool.acquire()
        try:
            worker = slot.worker
            assert worker is not None
            worker.settle([name])
            self._publish(pool, slot, force=True)
        except ModelWasCalled as exc:
            pool.poison(exc)
            raise
        finally:
            pool.release(slot)

    def _knows(self, key: str, options: Options, profile: Profile, exact: bool = False) -> bool:
        return self._view(options.mode, [profile]).name_for(key, exact) is not None

    def _lookup(self, key: str, options: Options, profile: Profile, exact: bool = False) -> ServerEntry:
        """Resolve in one profile's own view. Before rejecting a server that is still connecting, or one that is
        unusable only because an expired failure report says so, give it another chance on a worker."""
        mode = options.mode
        view = self._view(mode, [profile])
        try:
            return view.resolve(key, profile.name, exact)
        except RegistryError:
            name = view.name_for(key, exact)
            if name is None:
                raise
            status = next((e.status for e in view.entries() if e.name == name), "")
            if self.negative.expired((str(profile.path), mode), name):
                self._discover_one(profile, options, recheck=name)
            elif status == "pending":
                self._settle(profile, options, name)
            else:
                raise
        self._check_poison([profile], mode)
        return self._view(mode, [profile]).resolve(key, profile.name, exact)

    def _resolve(self, key: str, options: Options, exact: bool = False) -> ServerEntry:
        """The server entry for an alias, slug or name, resolved in each profile's own view (the same slugs that
        `servers()` lists). A given profile is used alone. Otherwise the default profile answers when the key names
        a usable server there, whatever other profiles were started; then the other profiles are started and the key
        must be usable in exactly one of them."""
        if options.profile is not None:
            profile = self._profile(options.profile)
            self._discover([profile], options, strict=True)
            return self._lookup(key, options, profile, exact)
        profiles, default = self._routing()
        problems: list[str] = []
        if default is not None:
            self._discover([default], options, strict=True)
            try:
                return self._lookup(key, options, default, exact)
            except RegistryError as exc:
                if self._knows(key, options, default, exact):
                    problems.append(str(exc))
        others = [p for p in profiles if p is not default]
        try:
            self._discover(others, options, strict=False)
        except WorkerError:
            if default is None:
                raise  # nothing could start at all
            # The default is up: the startup failures of the others are reported as their diagnostics below.
        with self._lock:
            up = [p for p in others if self._discovered.get((str(p.path), options.mode)) == self._generation]
        found: list[ServerEntry] = []
        for profile in up:
            try:
                found.append(self._lookup(key, options, profile, exact))
            except RegistryError as exc:
                if self._knows(key, options, profile, exact):
                    problems.append(str(exc))
        if len(found) == 1:
            return found[0]
        if found:
            names = ", ".join(e.profile.name for e in found)
            raise RegistryError(f"server {key!r} is usable in several profiles ({names}); pass a profile or set default_profile")
        with self._lock:
            paths = {str(p.path): p.name for p in profiles}
            broken = [f"profile {paths[path]!r} did not start: {err}" for (path, m), err in self._profile_errors.items()
                      if m == options.mode and path in paths]
        if problems or broken:
            raise RegistryError("; ".join([*problems, *broken]))
        known = sorted({e.slug for p in profiles for e in self._view(options.mode, [p]).entries()} | set(self.config().aliases))
        raise RegistryError(f"unknown server {key!r} (servers: {', '.join(known) or 'none'})")

    def _route(self, call: Call, options: Options, exact: bool = False) -> tuple[Profile, Call]:
        """The profile and the exact call (real server name) for a call whose server is an alias, slug or name.
        A built-in call runs in the given or default profile; a resource call routes by its `server` input. A call
        with `profile` is resolved in that profile only (an entry's profile path keeps a resolved call there)."""
        if call.profile is not None:
            options = replace(options, profile=call.profile)
        if call.server:
            entry = self._resolve(call.server, options, exact)
            return entry.profile, Call(entry.name, call.tool, call.input)
        target = call.input.get("server") if call.tool in RESOURCE_TOOLS else None
        if isinstance(target, str) and target:
            entry = self._resolve(target, options, exact)
            return entry.profile, Call("", call.tool, {**call.input, "server": entry.name})
        profile = self._profile(options.profile)
        self._discover([profile], options, strict=True)
        return profile, Call(call.server, call.tool, call.input)

    # -- calls --

    def call_each(self, calls: Sequence[Call], options: Options, coalesce_ttl: float = 0.0, *,
                  exact: bool = False) -> list[Answer | ToolFailed]:
        """Run `calls`: per profile, in parallel in one turn of one worker. A call that cannot be routed or fails
        gives a ToolFailed in its place. With `coalesce_ttl > 0` identical calls (same pool, server, tool and
        input) share one upstream call while it runs, and a successful answer serves for `coalesce_ttl` seconds.
        With `exact`, servers (and the `server` input of the resource tools) must be exact server names: no alias
        or slug can reroute a call that was authorized for one server."""
        self._check_open()
        with self._lock:
            self.requests += 1
        for c in calls:
            json.dumps(dict(c.input))  # a non-JSON input fails here, before anything runs
        self.config()
        out: list[Answer | ToolFailed | None] = [None] * len(calls)
        routed: list[tuple[int, Profile, Call]] = []
        for index, c in enumerate(calls):
            try:
                profile, real = self._route(c, options, exact)
            except (RegistryError, ConfigError) as exc:
                out[index] = ToolFailed(c, str(exc))
                continue
            routed.append((index, profile, real))
        with self._lock:
            # One generation for the whole request: after a refresh, new requests never join or reuse its calls.
            coalescer = self.coalescer
            pools = {index: self._pool(profile, options) for index, profile, _ in routed}
        for pool in pools.values():
            error = pool.poisoned  # never serve a cached or joined answer from a poisoned pool
            if error is not None:
                raise error
        type Item = tuple[int, Call, object, Future[Answer | ToolFailed] | None]
        groups: dict[PoolKey, tuple[Pool, list[Item]]] = {}
        joined: list[tuple[int, Future[Answer | ToolFailed]]] = []
        led: list[tuple[object, Future[Answer | ToolFailed]]] = []
        try:
            for index, _, real in routed:
                pool = pools[index]
                ckey: object = None
                future: Future[Answer | ToolFailed] | None = None
                if coalesce_ttl > 0:
                    ckey = (pool.key, real.server, real.tool, _canonical(real.input))
                    claim = coalescer.claim(ckey, coalesce_ttl)
                    if claim.answer is not None:
                        out[index] = claim.answer
                        continue
                    assert claim.future is not None
                    if not claim.lead:
                        joined.append((index, claim.future))
                        continue
                    future = claim.future
                    led.append((ckey, future))
                groups.setdefault(pool.key, (pool, []))[1].append((index, real, ckey, future))
            errors: list[tuple[list[int], BaseException]] = []  # (the calls it hit, the failure)

            def run(pool: Pool, items: list[Item]) -> None:
                try:
                    answers = self._dispatch(pool, [real for _, real, _, _ in items], options)
                except BaseException as exc:
                    for _, _, ckey, future in items:
                        if future is not None:
                            coalescer.settle(ckey, future, error=exc)
                    errors.append(([index for index, _, _, _ in items], exc))
                    return
                for (index, _, ckey, future), answer in zip(items, answers, strict=True):
                    out[index] = answer
                    if future is not None:
                        coalescer.settle(ckey, future, answer)

            batches = list(groups.values())
            if len(batches) == 1:
                run(*batches[0])
            else:
                threads = [threading.Thread(target=run, args=batch, daemon=True) for batch in batches]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
            for index, future in joined:
                try:
                    out[index] = future.result()
                except BaseException as exc:
                    errors.append(([index], _fresh(exc)))
            if errors:
                # A possible model call is always fatal. Otherwise a failure hits only its own group: when other
                # calls of this request finished (or were refused while routing), their outcomes stand and the hit
                # calls become ToolFailed, so a caller never repeats a write that already ran. A request where
                # nothing finished raises the failure as before.
                fatal = next((e for _, e in errors if isinstance(e, ModelWasCalled)), None)
                if fatal is not None:
                    raise fatal
                interrupt = next((e for _, e in errors if not isinstance(e, Exception)), None)
                if interrupt is not None:
                    raise interrupt
                if all(a is None for a in out):
                    raise errors[0][1]
                for indexes, exc in errors:
                    for index in indexes:
                        out[index] = ToolFailed(calls[index], f"{type(exc).__name__}: {exc}")
        finally:
            for ckey, future in led:
                if not future.done():
                    coalescer.settle(ckey, future, error=WorkerError("the leading call was abandoned"))
        return [a for a in out if a is not None]

    def _dispatch(self, pool: Pool, calls: Sequence[Call], options: Options) -> list[Answer | ToolFailed]:
        for _ in range(3):
            try:
                slot = pool.acquire()
                break
            except PoolRetired:
                pool = self._pool(pool.profile, options)  # a refresh replaced it: nothing ran yet
        else:
            raise WorkerError("the worker pool kept being refreshed")
        worker = slot.worker
        assert worker is not None
        try:
            try:
                answers = worker.call_each(calls)
            except ModelWasCalled as exc:
                pool.poison(exc)
                raise
            with self._lock:
                self.dispatched += len(calls)
            try:
                self._publish(pool, slot)
            except ModelWasCalled as exc:
                pool.poison(exc)
                raise
            except WorkerError as exc:
                self._log(f"could not refresh tool specs after a call: {exc}")
            return answers
        finally:
            pool.release(slot)

    # -- discovery API --

    def servers(self, options: Options) -> list[ServerEntry]:
        """Every server of the routable profiles (or of the given profile) in this mode."""
        self._check_open()
        if options.profile is not None:
            profile = self._profile(options.profile)
            self._discover([profile], options, strict=True)
            return self._view(options.mode, [profile]).entries()
        # The default profile must start; another profile that fails only drops out of the list (unless all do).
        profiles, default = self._routing()
        if default is not None:
            self._discover([default], options, strict=True)
        self._discover(profiles, options, strict=False)
        # One view per profile: the slugs listed are the ones `_resolve` accepts for that profile.
        entries = [e for p in profiles for e in self._view(options.mode, [p]).entries()]
        return sorted(entries, key=lambda e: (e.slug, e.profile.name))

    def resolve(self, key: str, options: Options, exact: bool = False) -> ServerEntry:
        """The entry (exact server name, profile, tools) that an alias, slug or name routes to now."""
        self._check_open()
        return self._resolve(key, options, exact)

    def tools(self, key: str, options: Options) -> list[ToolSpec]:
        """Full tool schemas of one server, or of the enabled built-ins for `key == ""`."""
        self._check_open()
        if not key:
            profile = self._profile(options.profile)
            self._discover([profile], options, strict=True)
            with self._lock:
                snap = self._snapshots.get((str(profile.path), options.mode))
            return [s for s in (snap.specs if snap else ()) if not s.server]
        return list(self._resolve(key, options).tools)

    def schema(self, key: str, tool: str, options: Options) -> ToolSpec:
        specs = self.tools(key, options)
        for spec in specs:
            if spec.name in (tool, sanitize_name(tool)):
                return spec
        names = ", ".join(s.name for s in specs[:25]) or "none"
        raise RegistryError(f"server {key!r} has no tool {tool!r} (tools: {names})")

    # -- lifecycle --

    def worker_count(self) -> int:
        with self._lock:
            pools = [*self._pools.values(), *self._retiring]
        return sum(p.count() for p in pools)

    def status(self) -> dict[str, object]:
        with self._lock:
            pools = list(self._pools.values())
            retiring = list(self._retiring)
            config_error = self._config_error
            generation = self._generation
            coalescer, negative = self.coalescer, self.negative
        return {
            "workers": self.worker_count(), "requests": self.requests, "dispatched": self.dispatched,
            "generation": generation, "uptime": round(time.monotonic() - self.started, 1),
            "profiles": [p.name for p in self._profiles], "config_error": config_error, "coalesce": coalescer.stats(),
            "negative_cache": negative.rows(),
            "settings": {"max_workers": self.settings.max_workers, "burst_after": self.settings.burst_after,
                         "burst_idle": self.settings.burst_idle, "last_idle": self.settings.last_idle,
                         "negative_ttl": self.settings.negative_ttl},
            "pools": [p.describe() for p in pools], "retiring": [p.describe() for p in retiring if p.count()],
        }

    def refresh(self) -> dict[str, object]:
        """Start a new generation: new pools, discovery, coalescer and negative cache; config and profiles reloaded.
        Old workers close (idle ones now, busy ones when their call ends); their results reach only their callers."""
        with self._lock:
            self._generation += 1
            old = list(self._pools.values())
            self._retiring.extend(old)
            self._pools.clear()
            self._snapshots.clear()
            self._discovered.clear()
            self._profile_errors.clear()
            self.negative = NegativeCache(self.settings.negative_ttl)
            self.coalescer = Coalescer()
            self._load()
            generation = self._generation
        for pool in old:
            pool.retire_all()
        return {"generation": generation, "retired_pools": len(old), "profiles": [p.name for p in self._profiles]}

    def _reap_loop(self) -> None:
        while not self._closed.wait(self.settings.tick):
            with self._lock:
                pools = [*self._pools.values(), *self._retiring]
            for pool in pools:
                with contextlib.suppress(Exception):
                    pool.reap()
            with self._lock:
                self._retiring = [p for p in self._retiring if p.count()]

    def _check_open(self) -> None:
        if self._closed.is_set():
            raise DaemonError("the hub is closed")

    def close(self) -> None:
        """Close every pool. After this no pool is created, so no worker can start."""
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            pools = [*self._pools.values(), *self._retiring]
            self._pools.clear()
            self._retiring.clear()
        threads = [threading.Thread(target=p.close, daemon=True) for p in pools]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)


# --- Paths, environment and spawning --------------------------------------------------------------------


def cache_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    base = Path(source["XDG_CACHE_HOME"]) if source.get("XDG_CACHE_HOME") else Path.home() / ".cache"
    return base / "claude-mcp-call"


def default_socket_path(env: Mapping[str, str] | None = None) -> Path:
    """`$XDG_CACHE_HOME/claude-mcp-call/daemon.sock` (or `~/.cache/...`)."""
    return cache_dir(env) / "daemon.sock"


def socket_path(path: str | os.PathLike[str] | None = None) -> Path:
    """An absolute socket path (relative paths are taken from the current folder now, before any daemon changes
    folder), or the default one."""
    return Path(path).expanduser().absolute() if path is not None else default_socket_path()


def _check_path(path: Path) -> None:
    if len(os.fsencode(path)) > SUN_PATH_MAX:
        raise DaemonError(f"socket path {path} is longer than {SUN_PATH_MAX} bytes; set a shorter XDG_CACHE_HOME")


def socket_dir(path: Path, *, create: bool) -> Path:
    """The folder of a socket, checked. The application's own cache folder is made private (0700). Any other folder
    is created 0700 when missing, but an existing one is never changed: it must be a folder this user owns that
    nobody else can write to. With `create=False` a missing folder means no daemon."""
    parent = path.parent
    if parent.absolute() == cache_dir().absolute():
        return private_dir(parent)
    try:
        info = parent.stat()
    except FileNotFoundError:
        if not create:
            raise DaemonError(f"no claude-mcp-call daemon at {path}") from None
        # Another client may create it at the same moment: accept that, then check what exists.
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        info = parent.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonError(f"{parent} is not a folder")
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise DaemonError(f"{parent} must belong to you and be writable only by you (mode {oct(info.st_mode & 0o777)}, "
                          f"owner {info.st_uid}); choose another socket folder")
    return parent


class Meta(NamedTuple):
    """Files the daemon of one socket keeps: its pid lock, its log and the client start lock."""

    pidfile: Path
    log: Path
    start: Path


def meta_paths(path: str | os.PathLike[str] | None = None) -> Meta:
    """The daemon's own files for a socket. The default socket keeps them beside it, in the application's cache
    folder. Any other socket keeps them in `$XDG_CACHE_HOME/claude-mcp-call/sockets/<hash of the full socket
    path>/`, so files that happen to sit next to a custom socket are never touched."""
    target = socket_path(path)
    if target == default_socket_path():
        folder = private_dir(target.parent)
    else:
        digest = hashlib.sha256(os.fsencode(target)).hexdigest()[:32]
        folder = private_dir(private_dir(private_dir(cache_dir()) / "sockets") / digest)
    return Meta(folder / "daemon.pid", folder / "daemon.log", folder / "daemon.start")


def daemon_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The daemon's environment: nested Claude Code session variables and CLAUDE_CONFIG_DIR scrubbed, like a
    worker's, so the session that happened to start the daemon never routes anyone's profile."""
    source = os.environ if base is None else base
    return {k: v for k, v in source.items()
            if k not in NESTED_SESSION_VARS and k not in PRIVATE_VARS
            and not (k.startswith(SCRUBBED_PREFIXES) and k not in KEPT_PREFIXED_VARS)}


SPAWN_BOUND = 0  # the new daemon listens
SPAWN_BUSY = 3  # another daemon owns the socket


def spawn_daemon(path: Path, timeout: float = 20.0) -> int:
    """Start a detached daemon for `path` (double fork: it is never this process's child) and wait until it either
    listens (SPAWN_BOUND) or found another daemon holding the lock (SPAWN_BUSY). Any other code is a failure."""
    path = socket_path(path)
    folder = socket_dir(path, create=True)
    log = meta_paths(path).log
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
            if os.fstat(fd).st_size > 1_000_000:
                os.ftruncate(fd, 0)
        # -P: never import from the current folder; cwd: the private cache folder.
        proc = subprocess.Popen([sys.executable, "-P", "-m", "claude_mcp_call.daemon", "serve", "--socket", str(path), "--detach"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=fd, cwd=folder, env=daemon_env(),
                                start_new_session=True, close_fds=True)
    finally:
        os.close(fd)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise DaemonError(f"the daemon did not start within {timeout:.0f} s; see {log}") from None


def start_daemon(path: Path, timeout: float = 20.0) -> socket.socket:
    """Connect to the daemon at `path`, starting it first if none answers. Starts are serialized with a lock file
    next to the socket: the socket is checked again under it, and the lock is held until the started daemon
    listens, so no other start can leave a stray daemon behind."""
    path = socket_path(path)
    socket_dir(path, create=True)
    meta = meta_paths(path)
    fd = os.open(meta.start, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DaemonError(f"another client kept starting the daemon at {path} for {timeout:.0f} s") from None
                time.sleep(0.02)
        try:
            return _connect(path)
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        code = spawn_daemon(path, max(1.0, deadline - time.monotonic()))
        if code not in (SPAWN_BOUND, SPAWN_BUSY):
            raise DaemonError(f"the daemon failed to start (exit {code}); see {meta.log}")
        while True:
            try:
                return _connect(path)
            except (FileNotFoundError, ConnectionRefusedError) as exc:
                if time.monotonic() >= deadline:
                    raise DaemonError(f"the daemon at {path} did not accept connections within {timeout:.0f} s; "
                                      f"see {meta.log}") from exc
                time.sleep(0.02)
    finally:
        os.close(fd)  # releases the start lock


def _connect(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(path))
    except BaseException:
        sock.close()
        raise
    return sock


class _NotSent(DaemonError):
    """The request never reached the daemon, so sending it again cannot run it twice."""


LOST = "lost the connection to the daemon (it exited or crashed) before an answer arrived; the request may or may not have run"


def is_older(version: object, than: str) -> bool:
    """Whether a release version such as 1.2.0 is older. Unknown versions never are, so two installs of which one has
    no version do not replace each other's daemon in turn."""
    def parts(text: object) -> tuple[int, ...] | None:
        numbers = str(text).split(".")
        return tuple(map(int, numbers)) if len(numbers) > 1 and all(n.isdecimal() for n in numbers) else None

    old, new = parts(version), parts(than)
    return old is not None and new is not None and old < new


class DaemonConnection:
    """One client connection: thread-safe, pipelined requests matched by id. It starts the daemon when no daemon
    answers, and reconnects (restarting it) after a crash. A request whose connection broke before its answer
    raises DaemonError, because it may have run; requests marked idempotent are sent again."""

    def __init__(self, path: Path | None = None, *, autostart: bool = True, start_timeout: float = 20.0):
        self.path = socket_path(path)
        self.autostart = autostart
        self.start_timeout = start_timeout
        self.daemon_pid: int | None = None
        self._lock = threading.Lock()  # the current socket
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._pending: dict[int, tuple[socket.socket, Future[object]]] = {}
        self._ids = itertools.count(1)
        self._closed = False

    def _open(self) -> socket.socket:
        _check_path(self.path)
        socket_dir(self.path, create=self.autostart)
        try:
            return _connect(self.path)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            if not self.autostart:
                raise DaemonError(f"no claude-mcp-call daemon at {self.path}") from exc
        return start_daemon(self.path, self.start_timeout)

    def _ensure(self) -> socket.socket:
        with self._lock:
            if self._closed:
                raise DaemonError("connection closed")
            if self._sock is not None:
                return self._sock
            for _ in range(3):
                sock = self._open()
                threading.Thread(target=self._read, args=(sock,), name="cmcp-client-reader", daemon=True).start()
                # The hello makes the daemon count this connection before any call is sent, so an idle exit
                # cannot swallow a call.
                try:
                    hello = self._roundtrip(sock, "hello", {}, 30.0)
                except DaemonError:
                    self._close_sock(sock)
                    continue
                info = hello if isinstance(hello, dict) else {}
                # A daemon that an upgrade left behind reads neither new config keys nor new code.
                if info.get("protocol") != PROTOCOL or is_older(info.get("version"), VERSION):
                    with contextlib.suppress(DaemonError):
                        self._roundtrip(sock, "shutdown", {}, 10.0)
                    self._close_sock(sock)
                    _wait_gone(self.path, 10.0)
                    continue
                pid = info.get("pid")
                self.daemon_pid = pid if isinstance(pid, int) else None
                self._sock = sock
                return sock
            raise DaemonError(f"could not open a working connection to the daemon at {self.path}")

    @staticmethod
    def _close_sock(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _forget(self, sock: socket.socket) -> None:
        with self._lock:
            if self._sock is sock:
                self._sock = None
        self._close_sock(sock)

    def _read(self, sock: socket.socket) -> None:
        try:
            with sock.makefile("rb") as reader:
                for line in reader:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(message, dict) or not isinstance(message.get("id"), int):
                        continue
                    with self._pending_lock:
                        entry = self._pending.pop(message["id"], None)
                    if entry is None:
                        continue
                    future = entry[1]
                    error = message.get("error")
                    if isinstance(error, dict):
                        try:
                            raise_remote(error)
                        except Exception as exc:
                            future.set_exception(exc)
                    else:
                        future.set_result(message.get("result"))
        except OSError, ValueError:
            pass
        # Fail what is still waiting on this socket first: `_ensure` may hold `_lock` while it waits for a hello.
        with self._pending_lock:
            lost = [rid for rid, (owner, _) in self._pending.items() if owner is sock]
            futures = [self._pending.pop(rid)[1] for rid in lost]
        for future in futures:
            if not future.done():
                future.set_exception(DaemonError(LOST))
        with self._lock:
            if self._sock is sock:
                self._sock = None

    def _roundtrip(self, sock: socket.socket, method: str, params: Mapping[str, object], timeout: float | None) -> object:
        rid = next(self._ids)
        # Serialize first: an input that is not JSON fails here and leaves nothing pending.
        line = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": dict(params)}, separators=(",", ":")) + "\n"
        future: Future[object] = Future()
        with self._pending_lock:
            self._pending[rid] = (sock, future)
        try:
            with self._send_lock:
                sock.sendall(line.encode())
        except OSError as exc:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise _NotSent(str(exc)) from exc
        try:
            return future.result(timeout)
        except TimeoutError as exc:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise DaemonError(f"the daemon did not answer {method} within {timeout} s") from exc

    def request(self, method: str, params: Mapping[str, object] | None = None, *, idempotent: bool = False,
                timeout: float | None = None) -> object:
        """Send one request and return its result, raising the remote error as its own class."""
        attempts = 3
        for attempt in range(1, attempts + 1):
            sock = self._ensure()
            try:
                return self._roundtrip(sock, method, params or {}, timeout)
            except _NotSent:
                self._forget(sock)
                if attempt == attempts:
                    raise DaemonError(f"could not send {method} to the daemon at {self.path}") from None
            except DaemonError as exc:
                if str(exc) == LOST:
                    self._forget(sock)
                    if idempotent and attempt < attempts:
                        continue
                raise
        raise DaemonError(f"could not send {method} to the daemon at {self.path}")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            sock, self._sock = self._sock, None
        if sock is not None:
            self._close_sock(sock)


def _wait_gone(path: Path, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _connect(path).close()
        except OSError:
            return True
        time.sleep(0.05)
    return False


def stop_daemon(path: Path | None = None, timeout: float = 15.0) -> bool:
    """Ask the daemon at `path` to shut down and wait until that is confirmed: the socket no longer answers, the
    lock is free and the process has exited. False when no daemon was running; DaemonError when the shutdown
    cannot be confirmed within `timeout`."""
    target = socket_path(path)
    try:
        sock = _connect(target)
    except OSError:
        return False
    with sock, sock.makefile("rb") as reader:
        sock.settimeout(timeout)
        try:
            sock.sendall(b'{"jsonrpc":"2.0","id":1,"method":"shutdown","params":{}}\n')
            line = reader.readline(65536)
        except OSError as exc:
            raise DaemonError(f"could not ask the daemon at {target} to stop: {exc}") from exc
    # The daemon names its own pid and lock file; fall back to where this process expects them.
    try:
        reply = json.loads(line).get("result") or {}
    except ValueError, AttributeError:
        reply = {}
    pid = reply.get("pid") if isinstance(reply.get("pid"), int) else None
    pidfile = Path(reply["pidfile"]) if isinstance(reply.get("pidfile"), str) else meta_paths(target).pidfile
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _accepts(target) and not _locked(pidfile) and (pid is None or not _pid_alive(pid)):
            return True
        time.sleep(0.05)
    raise DaemonError(f"the daemon at {target} (pid {pid}) did not confirm its shutdown within {timeout:.0f} s")


def _accepts(path: Path) -> bool:
    try:
        _connect(path).close()
    except OSError:
        return False
    return True


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip() or "0") or None
    except OSError, ValueError:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _locked(pidfile: Path) -> bool:
    """True while some daemon holds the lock on `pidfile`."""
    try:
        fd = os.open(pidfile, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# --- The server ---------------------------------------------------------------------------------------


class DaemonServer:
    """A `Hub` behind a `0600` Unix socket in a `0700` folder. One daemon per socket, enforced by an exclusive lock
    on the pid file; a socket file left by a crashed daemon is replaced."""

    def __init__(self, path: Path | None = None, *, hub: Hub | None = None, idle_exit: float = IDLE_EXIT,
                 log: Callable[[str], None] | None = None):
        self.path = socket_path(path)
        self.pidfile = meta_paths(self.path).pidfile
        self.idle_exit = idle_exit
        self._log = log or _stderr_log
        self.hub = hub or Hub(settings=PoolSettings.from_env(), log=self._log)
        self._stop = threading.Event()
        self._conn_lock = threading.Lock()
        self._connections = 0
        self._listener: socket.socket | None = None
        self._lock_fd: int | None = None
        self._inode: int | None = None
        self.started = time.monotonic()

    def bind(self) -> None:
        """Take the lock, clear a stale socket and listen. Raises DaemonRunning when another daemon owns it."""
        _check_path(self.path)
        socket_dir(self.path, create=True)
        pidfile = self.pidfile
        fd = os.open(pidfile, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise DaemonRunning(f"another daemon owns {self.path}") from None
        os.fchmod(fd, 0o600)
        self._lock_fd = fd
        with contextlib.suppress(FileNotFoundError):
            mode = os.lstat(self.path).st_mode
            if not stat.S_ISSOCK(mode):
                raise DaemonError(f"{self.path} exists and is not a socket; remove it")
            os.unlink(self.path)  # the lock proves no live daemon owns this socket: it is stale
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            listener.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        listener.listen(128)
        listener.settimeout(0.2)
        self._listener = listener
        self._inode = os.stat(self.path).st_ino
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())

    def serve_forever(self) -> None:
        if self._listener is None:
            self.bind()
        listener = self._listener
        assert listener is not None
        self._log(f"daemon {os.getpid()} listening on {self.path} (version {VERSION})")
        idle_since = time.monotonic()
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    conn = None
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                if conn is not None:
                    conn.settimeout(None)
                    with self._conn_lock:
                        self._connections += 1
                    threading.Thread(target=self._serve_connection, args=(conn,), name="cmcp-conn", daemon=True).start()
                with self._conn_lock:
                    busy = self._connections > 0
                if busy or self.hub.worker_count() > 0:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since >= self.idle_exit:
                    self._log(f"no workers and no connections for {self.idle_exit:.0f} s: exiting")
                    break
        finally:
            self._teardown()

    def _teardown(self) -> None:
        self._stop.set()
        if self._listener is not None:
            with contextlib.suppress(OSError):
                self._listener.close()
            self._listener = None
        with contextlib.suppress(OSError):
            if self._inode is not None and os.stat(self.path).st_ino == self._inode:
                os.unlink(self.path)
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                os.ftruncate(self._lock_fd, 0)
            os.close(self._lock_fd)  # releases the lock: a new daemon may start while our workers close
            self._lock_fd = None
        self.hub.close()
        self._log(f"daemon {os.getpid()} stopped")

    def shutdown(self) -> None:
        self._stop.set()

    def _serve_connection(self, conn: socket.socket) -> None:
        write_lock = threading.Lock()

        def send(message: Mapping[str, object]) -> None:
            data = (json.dumps(message, separators=(",", ":"), default=str) + "\n").encode()
            with write_lock, contextlib.suppress(OSError):
                conn.sendall(data)

        try:
            with conn.makefile("rb") as reader:
                while True:
                    line = reader.readline(MAX_LINE)
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request too large"}})
                        break
                    if line.strip():
                        threading.Thread(target=self._answer, args=(line, send), name="cmcp-request", daemon=True).start()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()
            with self._conn_lock:
                self._connections -= 1

    def _answer(self, line: bytes, send: Callable[[Mapping[str, object]], None]) -> None:
        rid: object = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("request must be an object")
            rid = message.get("id")
            method = message.get("method")
            if not isinstance(method, str):
                raise ValueError("method must be a string")
            result = self.handle(method, _obj(message.get("params") or {}, "params"))
        except _UnknownMethod as exc:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": str(exc), "data": {"type": "LookupError"}}})
            return
        except Exception as exc:
            code = -32602 if isinstance(exc, ValueError) else -32000
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": str(exc), "data": {"type": type(exc).__name__}}})
            return
        send({"jsonrpc": "2.0", "id": rid, "result": result})
        if method == "shutdown":
            self.shutdown()

    def handle(self, method: str, params: Mapping[str, object]) -> object:
        hub = self.hub
        match method:
            case "hello":
                return {"protocol": PROTOCOL, "version": VERSION, "pid": os.getpid()}
            case "call_each":
                options = Options.from_json(params.get("options"))
                calls = [decode_call(c) for c in _list(params.get("calls", []), "calls")]
                ttl = _num(params.get("coalesce_ttl", 0.0), "coalesce_ttl")
                exact = params.get("exact", False)
                if not isinstance(exact, bool):
                    raise ValueError("exact must be a boolean")
                return [encode_outcome(a) for a in hub.call_each(calls, options, ttl, exact=exact)]
            case "resolve":
                return encode_entry(hub.resolve(_str(params.get("server"), "server"), Options.from_json(params.get("options"))))
            case "servers":
                return [encode_entry(e) for e in hub.servers(Options.from_json(params.get("options")))]
            case "tools":
                server = _str(params.get("server", ""), "server")
                return [encode_spec(s) for s in hub.tools(server, Options.from_json(params.get("options")))]
            case "schema":
                return encode_spec(hub.schema(_str(params.get("server"), "server"), _str(params.get("tool"), "tool"),
                                              Options.from_json(params.get("options"))))
            case "status":
                with self._conn_lock:
                    connections = self._connections
                return {"pid": os.getpid(), "version": VERSION, "protocol": PROTOCOL, "socket": str(self.path),
                        "connections": connections, "idle_exit": self.idle_exit, **hub.status()}
            case "refresh":
                return hub.refresh()
            case "shutdown":
                return {"stopping": True, "pid": os.getpid(), "pidfile": str(self.pidfile)}
        raise _UnknownMethod(f"unknown method {method!r}")


class _UnknownMethod(LookupError):
    pass


def _stderr_log(message: str) -> None:
    sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    sys.stderr.flush()


# --- Entry point --------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m claude_mcp_call.daemon", description="The claude-mcp-call daemon.")
    parser.add_argument("command", choices=["serve", "status", "stop", "refresh"])
    parser.add_argument("--socket", type=Path, default=None, help="socket path (default: $XDG_CACHE_HOME/claude-mcp-call/daemon.sock)")
    parser.add_argument("--detach", action="store_true", help="serve: fork into the background first")
    args = parser.parse_args(argv)
    path = socket_path(args.socket)
    if args.command == "serve":
        ready: int | None = None
        if args.detach:
            # The launcher waits until the daemon listens or loses the lock, and exits with that result.
            read_end, ready = os.pipe()
            if os.fork() > 0:
                os.close(ready)
                with os.fdopen(read_end, "rb") as pipe:
                    result = pipe.read()
                os._exit({b"bound": SPAWN_BOUND, b"busy": SPAWN_BUSY}.get(result, 1))
            os.close(read_end)
            os.setsid()

        def report(result: bytes) -> None:
            if ready is not None:
                with contextlib.suppress(OSError):
                    os.write(ready, result)
                os.close(ready)

        idle_exit = _env_float(os.environ, "CMCP_DAEMON_IDLE_EXIT", IDLE_EXIT)
        server = DaemonServer(path, idle_exit=idle_exit if idle_exit > 0 else math.inf)
        try:
            server.bind()
        except DaemonRunning:
            report(b"busy")
            return
        except BaseException:
            report(b"error")
            raise
        report(b"bound")
        signal.signal(signal.SIGTERM, lambda *_: server.shutdown())
        signal.signal(signal.SIGINT, lambda *_: server.shutdown())
        server.serve_forever()
        return
    if args.command == "stop":
        print("stopped" if stop_daemon(path) else "not running")
        return
    conn = DaemonConnection(path, autostart=False)
    try:
        result = conn.request(args.command, {}, idempotent=args.command == "status")
    finally:
        conn.close()
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
