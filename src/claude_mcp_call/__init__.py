"""Call MCP tools, resources and Claude Code built-ins through Claude Code, with no model call.

Layer 1 (this release slice): `Worker` drives one warm `claude -p` process over `stream-json` against a local
`127.0.0.1` fake `/v1/messages` server, so no request ever reaches a real model. `verify()` proves it.
"""

from .config import Config, ConfigError, Profile, discover_profiles, load_config, resolve_profile
from .engine import (
    Answer,
    Call,
    Image,
    ModelWasCalled,
    ServerInfo,
    ToolFailed,
    ToolSpec,
    Worker,
    WorkerError,
    WorkerState,
)
from .registry import Registry, RegistryError, ServerEntry, derive_slug
from .verify import VerifyFailed, VerifyReport, main, verify

__all__ = [
    "Answer",
    "Call",
    "Config",
    "ConfigError",
    "Image",
    "ModelWasCalled",
    "Profile",
    "Registry",
    "RegistryError",
    "ServerEntry",
    "ServerInfo",
    "ToolFailed",
    "ToolSpec",
    "VerifyFailed",
    "VerifyReport",
    "Worker",
    "WorkerError",
    "WorkerState",
    "derive_slug",
    "discover_profiles",
    "load_config",
    "main",
    "resolve_profile",
    "verify",
]
