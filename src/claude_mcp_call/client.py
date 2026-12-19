"""The Python API: one `Client` over the shared daemon (default) or over an in-process pool of direct Workers.

    with Client() as c:
        chat = c["chat"]                                    # alias, slug or exact server name
        print(chat.read_profile())                          # a call, returns Answer (a str with .images)
        me, rooms = c.call_many([c["docs"].call("get_me"), chat.call("search_channels", query="general")])
        spec = chat.schema("read_channel")

Servers route by name across every Claude Code profile (default profile first). Calls from one `call_many` or
`call_each` run in parallel in one turn; separate calls (other threads, other clients) never wait for each other's
turn. `coalesce_ttl` lets identical reads share one upstream call.
"""

import atexit
import dataclasses
import math
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Self

from .daemon import (
    DaemonConnection,
    Hub,
    Options,
    PoolSettings,
    decode_entry,
    decode_outcome,
    decode_spec,
    default_socket_path,
    encode_call,
    normalize_profile,
)
from .engine import Answer, Call, ToolFailed, ToolInput, ToolSpec
from .registry import ServerEntry

__all__ = ["Client", "Server", "Tool", "call", "call_each", "call_many"]


def _merge(input: ToolInput | None, extra: Mapping[str, object]) -> dict[str, object]:
    return {**dict(input or {}), **extra}


class Client:
    """Call MCP tools, resources and built-ins through Claude Code at $0.

    `daemon=True` (default) uses the shared daemon, started on first use; workers stay warm across processes.
    `daemon=False` runs the workers in this process and closes them with the client.

    `profile` is a profile name or a CLAUDE_CONFIG_DIR path; None routes each server to the profile where it is
    connected (the default profile first). `cwd` loads that project's settings and `.mcp.json`. `chrome` adds Claude
    in Chrome. `builtin_tools` enables built-ins such as `WebFetch`. `deny` turns servers off. `coalesce_ttl` (seconds)
    is the default for every call: identical calls share one upstream call and a fresh answer; use it for reads only.
    `timeout` and `connect_timeout` apply to workers this client causes to start.
    """

    def __init__(self, *, daemon: bool = True, profile: str | os.PathLike[str] | None = None,
                 cwd: str | os.PathLike[str] | None = None, chrome: bool = False, builtin_tools: Iterable[str] = (),
                 deny: Iterable[str] = (), mcp_config: Iterable[str | os.PathLike[str]] = (), coalesce_ttl: float = 0.0,
                 timeout: float = 120.0, connect_timeout: float = 30.0, claude: Sequence[str] = ("claude",),
                 socket_path: str | os.PathLike[str] | None = None, autostart: bool = True,
                 settings: PoolSettings | None = None):
        self.options = Options.make(profile=profile, cwd=cwd, chrome=chrome, builtin_tools=builtin_tools, deny=deny,
                                    mcp_config=mcp_config, claude=claude, timeout=timeout, connect_timeout=connect_timeout)
        self.coalesce_ttl = float(coalesce_ttl)
        self.daemon = daemon
        self._hub: Hub | None = None
        self._conn: DaemonConnection | None = None
        if daemon:
            path = Path(socket_path) if socket_path is not None else default_socket_path()
            self._conn = DaemonConnection(path, autostart=autostart)
        else:
            # A direct worker stays warm for the client's life; burst workers still exit when idle.
            self._hub = Hub(settings=settings or PoolSettings(last_idle=math.inf))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        """Close this client. With the daemon, its workers stay warm for other clients."""
        if self._hub is not None:
            self._hub.close()
        if self._conn is not None:
            self._conn.close()

    def __getitem__(self, server: str) -> Server:
        return Server(self, server)

    def server(self, name: str) -> Server:
        return Server(self, name)

    def __repr__(self) -> str:
        return f"Client(daemon={self.daemon}, profile={self.options.profile!r})"

    # -- calls --

    def _ttl(self, coalesce_ttl: float | None) -> float:
        return self.coalesce_ttl if coalesce_ttl is None else float(coalesce_ttl)

    def call_each(self, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False) -> list[Answer | ToolFailed]:
        """Run `calls` in parallel (one turn per profile). A failed call gives a ToolFailed in its place. With
        `exact`, each server (and a resource tool's `server` input) must be an exact server name, never an alias or
        slug, so a call authorized for one server cannot be rerouted to another."""
        calls = [Call(c.server, c.tool, dict(c.input), normalize_profile(c.profile)) for c in calls]
        if not calls:
            return []
        ttl = self._ttl(coalesce_ttl)
        if self._hub is not None:
            return self._hub.call_each(calls, self.options, ttl, exact=exact)
        assert self._conn is not None
        result = self._conn.request("call_each", {"calls": [encode_call(c) for c in calls], "options": self.options.to_json(),
                                                  "coalesce_ttl": ttl, "exact": exact})
        if not isinstance(result, list):
            raise TypeError("daemon returned a malformed call_each result")
        return [decode_outcome(item) for item in result]

    def call_many(self, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False) -> list[Answer]:
        """Run `calls` in parallel. Raises the first ToolFailed."""
        out: list[Answer] = []
        for answer in self.call_each(calls, coalesce_ttl=coalesce_ttl, exact=exact):
            if isinstance(answer, ToolFailed):
                raise answer
            out.append(answer)
        return out

    def call(self, server: str, tool: str, input: ToolInput | None = None, *, coalesce_ttl: float | None = None,
             exact: bool = False, profile: str | None = None) -> Answer:
        """One call. `exact` takes `server` as an exact name; `profile` (a name or path, such as a resolved
        `ServerEntry.profile.path`) pins it to one profile."""
        return self.call_many([Call(server, tool, dict(input or {}), profile)], coalesce_ttl=coalesce_ttl, exact=exact)[0]

    def builtin(self, tool: str, input: ToolInput | None = None, *, coalesce_ttl: float | None = None) -> Answer:
        """A Claude Code built-in (enabled with `builtin_tools`, or the MCP resource tools)."""
        return self.call("", tool, input, coalesce_ttl=coalesce_ttl)

    def list_resources(self) -> Answer:
        """`ListMcpResourcesTool` over every server of the client's (or default) profile."""
        return self.builtin("ListMcpResourcesTool", {})

    # -- discovery --

    def servers(self) -> list[ServerEntry]:
        """Every MCP server of every profile (or of `profile`), with slug, status and diagnostic. Starts a worker
        per profile on first use."""
        if self._hub is not None:
            return self._hub.servers(self.options)
        assert self._conn is not None
        result = self._conn.request("servers", {"options": self.options.to_json()}, idempotent=True)
        return [decode_entry(item) for item in result] if isinstance(result, list) else []

    def resolve(self, server: str, *, profile: str | os.PathLike[str] | None = None) -> ServerEntry:
        """The server an alias, slug or name routes to now: its exact name, profile, status and tool schemas.
        `profile` (a name or path) resolves in that profile instead of the client's."""
        options = self.options if profile is None else dataclasses.replace(self.options, profile=normalize_profile(profile))
        if self._hub is not None:
            return self._hub.resolve(server, options)
        assert self._conn is not None
        return decode_entry(self._conn.request("resolve", {"server": server, "options": options.to_json()}, idempotent=True))

    def tools(self, server: str) -> list[ToolSpec]:
        """Full input schemas of one server's tools (`""`: the enabled built-ins)."""
        if self._hub is not None:
            return self._hub.tools(server, self.options)
        assert self._conn is not None
        result = self._conn.request("tools", {"server": server, "options": self.options.to_json()}, idempotent=True)
        return [decode_spec(item) for item in result] if isinstance(result, list) else []

    def schema(self, server: str, tool: str) -> ToolSpec:
        if self._hub is not None:
            return self._hub.schema(server, tool, self.options)
        assert self._conn is not None
        return decode_spec(self._conn.request("schema", {"server": server, "tool": tool, "options": self.options.to_json()},
                                              idempotent=True))

    # -- daemon --

    def status(self) -> dict[str, object]:
        """Workers, pools, coalescing and negative-cache state (of the daemon, or of this client's own pool)."""
        if self._hub is not None:
            return self._hub.status()
        assert self._conn is not None
        result = self._conn.request("status", {}, idempotent=True)
        return result if isinstance(result, dict) else {}

    def refresh(self) -> dict[str, object]:
        """Clear the negative and coalescing caches and restart workers, so new logins and servers show up."""
        if self._hub is not None:
            return self._hub.refresh()
        assert self._conn is not None
        result = self._conn.request("refresh", {})
        return result if isinstance(result, dict) else {}


class Server:
    """One server of a client. `srv.<tool>(**input)` or `srv["<tool>"](**input)` calls a tool; `srv.call(tool,
    **input)` builds a `Call` for `Client.call_many`."""

    __slots__ = ("client", "name")

    def __init__(self, client: Client, name: str):
        self.client = client
        self.name = name

    def __getattr__(self, tool: str) -> Tool:
        if tool.startswith("_"):
            raise AttributeError(tool)
        return Tool(self, tool)

    def __getitem__(self, tool: str) -> Tool:
        return Tool(self, tool)

    def __repr__(self) -> str:
        return f"Server({self.name!r})"

    def call(self, tool: str, input: ToolInput | None = None, /, **kwargs: object) -> Call:
        """A Call to run later with `Client.call_many` / `call_each`."""
        return Call(self.name, tool, _merge(input, kwargs))

    def run(self, tool: str, input: ToolInput | None = None, /, *, coalesce_ttl: float | None = None, **kwargs: object) -> Answer:
        """Call `tool` now (use this or `srv["tool"]` when a tool name clashes with a Server method)."""
        return self.client.call(self.name, tool, _merge(input, kwargs), coalesce_ttl=coalesce_ttl)

    def schema(self, tool: str) -> ToolSpec:
        return self.client.schema(self.name, tool)

    def tools(self) -> list[ToolSpec]:
        return self.client.tools(self.name)

    def resources(self) -> Answer:
        """`ListMcpResourcesTool` for this server."""
        return self.client.builtin("ListMcpResourcesTool", {"server": self.name})

    def read_resource(self, uri: str) -> Answer:
        """`ReadMcpResourceTool` for one resource of this server."""
        return self.client.builtin("ReadMcpResourceTool", {"server": self.name, "uri": uri})


class Tool:
    """A callable tool of one server."""

    __slots__ = ("name", "server")

    def __init__(self, server: Server, name: str):
        self.server = server
        self.name = name

    def __call__(self, input: ToolInput | None = None, /, **kwargs: object) -> Answer:
        return self.server.client.call(self.server.name, self.name, _merge(input, kwargs))

    def call(self, input: ToolInput | None = None, /, **kwargs: object) -> Call:
        return Call(self.server.name, self.name, _merge(input, kwargs))

    def schema(self) -> ToolSpec:
        return self.server.client.schema(self.server.name, self.name)

    def __repr__(self) -> str:
        return f"Tool({self.server.name!r}, {self.name!r})"


_default: Client | None = None
_default_lock = threading.Lock()


def default_client() -> Client:
    """The shared daemon-backed client of the module-level `call` functions."""
    global _default
    with _default_lock:
        if _default is None:
            _default = Client()
            atexit.register(_default.close)
        return _default


def call(server: str, tool: str, input: ToolInput | None = None, /, **kwargs: object) -> Answer:
    """One call through the daemon: `call("chat", "read_profile")`."""
    return default_client().call(server, tool, _merge(input, kwargs))


def call_many(calls: Sequence[Call]) -> list[Answer]:
    return default_client().call_many(calls)


def call_each(calls: Sequence[Call]) -> list[Answer | ToolFailed]:
    return default_client().call_each(calls)
