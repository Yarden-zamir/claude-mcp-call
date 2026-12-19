"""Call MCP tools, resources and Claude Code built-ins through Claude Code, with no model call.

`Client` is the API: it talks to a shared, auto-started daemon that keeps warm `claude -p` workers (or, with
`daemon=False`, runs them in this process). Every worker drives Claude Code over `stream-json` against a local
`127.0.0.1` fake `/v1/messages` server, so no request ever reaches a real model. `verify()` proves it.
`watch()` polls any tool or resource through the same workers and yields only new or changed records.
"""

from .cli import main
from .client import Client, Server, Tool, call, call_each, call_many
from .config import Config, ConfigError, Profile, discover_profiles, load_config, resolve_profile
from .daemon import DaemonError, PoolSettings, stop_daemon
from .engine import (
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
    WorkerState,
)
from .policy import ReadOnlyPolicy, Verdict
from .registry import Registry, RegistryError, ServerEntry, derive_slug
from .verify import VerifyFailed, VerifyReport, verify
from .watch import Event, Filters, Watcher, WatchError, WatchSpecError, watch

__all__ = [
    "Answer",
    "Call",
    "Client",
    "Config",
    "ConfigError",
    "DaemonError",
    "Event",
    "Filters",
    "Image",
    "ModelWasCalled",
    "OfferChanged",
    "PoolSettings",
    "Profile",
    "ReadOnlyPolicy",
    "Registry",
    "RegistryError",
    "Server",
    "ServerEntry",
    "ServerInfo",
    "Tool",
    "ToolFailed",
    "ToolSpec",
    "Verdict",
    "VerifyFailed",
    "VerifyReport",
    "WatchError",
    "WatchSpecError",
    "Watcher",
    "Worker",
    "WorkerError",
    "WorkerState",
    "call",
    "call_each",
    "call_many",
    "derive_slug",
    "discover_profiles",
    "load_config",
    "main",
    "resolve_profile",
    "stop_daemon",
    "verify",
    "watch",
]
