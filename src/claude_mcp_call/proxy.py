"""A standard MCP server that exposes Claude Code's MCP servers to any MCP client (Codex, Gemini, Cursor, T3 Code).

`cmcp mcp` speaks MCP JSON-RPC 2.0 over stdio (default) or loopback-only Streamable HTTP (`--http 127.0.0.1:PORT`).
It implements `initialize`, `ping`, `tools/list` (full input schemas), `tools/call` (text and native `image`
blocks), `resources/list` and `resources/read`, and serves every request through a `Client` (the shared daemon by
default), so many proxies share one set of warm workers.

One exposed server gives unprefixed tool names (`read_channel`); several (built-ins count as one more, `builtin`)
give `<alias>__<tool>`. `--read-only` lists and runs only the tools `ReadOnlyPolicy` permits.
"""

import base64
import contextlib
import http.server
import json
import re
import secrets
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import IO, Protocol
from urllib.parse import urlsplit

from .daemon import VERSION
from .engine import RESOURCE_TOOLS, Answer, OfferChanged, ToolFailed, ToolSpec
from .policy import ReadOnlyPolicy
from .registry import ServerEntry

__all__ = [
    "PROTOCOL_VERSIONS",
    "Backend",
    "HttpProxy",
    "Proxy",
    "parse_bind",
    "serve_stdio",
]

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
BUILTIN_SOURCE = "builtin"
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
RESOURCE_NOT_FOUND = -32002
MAX_BODY = 64 * 1024 * 1024
MAX_DISCARD = 1024 * 1024
MAX_SESSIONS = 1024
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1"})  # IPv4 loopback only: localhost means 127.0.0.1

type JSON = dict[str, object]


class Backend(Protocol):
    """What the proxy needs from a `Client`."""

    def servers(self) -> list[ServerEntry]: ...
    def resolve(self, server: str) -> ServerEntry: ...
    def tools(self, server: str) -> list[ToolSpec]: ...
    def call(self, server: str, tool: str, input: Mapping[str, object] | None = None, *,
             coalesce_ttl: float | None = None, exact: bool = False, profile: str | None = None) -> Answer: ...


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: object = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True, slots=True)
class Exposed:
    """One tool as the proxy offers it: `name` is the MCP name, `key` the server key the user gave, `server` the
    exact server name and `profile` the profile folder it was authorized for (`""` and None: a built-in)."""

    name: str
    key: str
    server: str
    spec: ToolSpec
    profile: str | None = None


def call_retrying(backend: Backend, server: str, tool: str, input: Mapping[str, object], profile: str | None) -> Answer:
    """One call bound to an exact server name in one profile folder (never rerouted by an alias, a slug or another
    profile). An `OfferChanged` (nothing ran, the offer moved under the plan) is tried once more, on the same server."""
    try:
        return backend.call(server, tool, input, exact=True, profile=profile)
    except OfferChanged:
        return backend.call(server, tool, input, exact=True, profile=profile)


def _prefix(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", key) or "server"


def stderr_log(message: str) -> None:
    sys.stderr.write(f"cmcp mcp: {message}\n")
    sys.stderr.flush()


class Proxy:
    """The protocol core, independent of the transport: `handle_payload` takes one decoded JSON-RPC message (or a
    batch) and returns the response (None for notifications).

    `only=None` offers every connected server; a sequence offers exactly those keys and must name at least one.
    Every tool and resource call is checked against `policy` and dispatched to the exact server name it was
    authorized for, so a refreshed alias or slug can never send it to another server."""

    def __init__(self, backend: Backend, *, only: Sequence[str] | None = None, builtins: Sequence[str] = (),
                 policy: ReadOnlyPolicy | None = None, log: Callable[[str], None] = stderr_log):
        self.backend = backend
        self.only = None if only is None else tuple(dict.fromkeys(k.strip() for k in only if k.strip()))
        if self.only is not None and not self.only:
            raise ValueError("--only names no server; leave it out to offer every connected server")
        self.builtins = tuple(dict.fromkeys(b for b in builtins if b and b not in RESOURCE_TOOLS))
        self.policy = policy or ReadOnlyPolicy(enabled=False)
        self.log = log
        self._lock = threading.Lock()
        self._table: dict[str, Exposed] | None = None
        self._resource_owner: dict[str, tuple[str, str, str]] = {}  # uri -> (key, exact server name, profile folder)

    # -- discovery --

    def keys(self) -> list[str]:
        """The server keys exposed: `--only`, else every connected server by its slug."""
        if self.only is not None:
            return list(self.only)
        seen: dict[str, None] = {}
        for entry in self.backend.servers():
            if entry.status == "connected":
                seen.setdefault(entry.slug)
        return list(seen)

    def _entries(self, keys: Sequence[str]) -> list[tuple[str, ServerEntry]]:
        out = []
        for key in keys:
            try:
                out.append((key, self.backend.resolve(key)))
            except Exception as exc:  # one server that cannot answer never hides the others
                self.log(f"server {key!r} is unavailable: {exc}")
        return out

    def build(self) -> dict[str, Exposed]:
        keys = self.keys()
        prefixed = len(keys) + (1 if self.builtins else 0) > 1
        table: dict[str, Exposed] = {}

        def add(key: str, server: str, spec: ToolSpec, source: str, profile: str | None = None) -> None:
            if not self.policy.classify(spec.name, [key, server] if server else []):
                return
            name = f"{_prefix(source)}__{spec.name}" if prefixed else spec.name
            if name in table:
                self.log(f"skipping {source}/{spec.name}: the name {name!r} is taken by {table[name].key or BUILTIN_SOURCE}")
                return
            table[name] = Exposed(name, key, server, spec, profile)

        for key, entry in self._entries(keys):
            for spec in entry.tools:
                if spec.server == entry.name:
                    add(key, entry.name, spec, key, str(entry.profile.path))
        if self.builtins:
            try:
                specs = self.backend.tools("")
            except Exception as exc:
                self.log(f"built-in tools are unavailable: {exc}")
                specs = []
            offered = {s.name: s for s in specs}
            for name in self.builtins:
                if name in offered:
                    add("", "", offered[name], BUILTIN_SOURCE)
                else:
                    self.log(f"built-in tool {name!r} is not offered by Claude Code")
        with self._lock:
            self._table = table
        return table

    def table(self) -> dict[str, Exposed]:
        with self._lock:
            table = self._table
        return table if table is not None else self.build()

    # -- JSON-RPC --

    def handle_payload(self, payload: object) -> object | None:
        if isinstance(payload, list):
            if not payload:
                return _error(None, INVALID_REQUEST, "empty batch")
            out = [r for r in (self.handle(m) for m in payload) if r is not None]
            return out or None
        return self.handle(payload)

    def handle(self, message: object) -> JSON | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(message.get("id") if isinstance(message, dict) else None, INVALID_REQUEST, "not a JSON-RPC 2.0 message")
        method = message.get("method")
        has_id = "id" in message
        rid = message.get("id")
        if not isinstance(method, str):
            if "result" in message or "error" in message:
                return None  # a response to a request we never send
            return _error(rid, INVALID_REQUEST, "missing method")
        if not has_id:
            return None  # notifications: initialized, cancelled, roots changed ...
        params = message.get("params", {})  # only a missing field defaults; null or [] is rejected
        if not isinstance(params, dict):
            return _error(rid, INVALID_PARAMS, "params must be an object")
        try:
            return {"jsonrpc": "2.0", "id": rid, "result": self.dispatch(method, params)}
        except RpcError as exc:
            return _error(rid, exc.code, exc.message, exc.data)
        except Exception as exc:
            return _error(rid, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}")

    def dispatch(self, method: str, params: JSON) -> JSON:
        match method:
            case "initialize":
                return self.initialize(params)
            case "ping":
                return {}
            case "tools/list":
                return {"tools": [self._describe(e) for e in self.build().values()]}
            case "tools/call":
                return self.call_tool(params)
            case "resources/list":
                return {"resources": self.list_resources()}
            case "resources/templates/list":
                return {"resourceTemplates": []}
            case "resources/read":
                return self.read_resource(params)
            case "logging/setLevel":
                return {}
        raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    def initialize(self, params: JSON) -> JSON:
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        mode = " Read-only mode: only tools the read-only classifier permits are listed and run." if self.policy.restricts else ""
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False, "subscribe": False}},
            "serverInfo": {"name": "claude-mcp-call", "title": "claude-mcp-call", "version": VERSION},
            "instructions": "Tools and resources of the MCP servers that Claude Code is connected to, called through "
                            f"Claude Code with no model call.{mode}",
        }

    @staticmethod
    def _describe(item: Exposed) -> JSON:
        spec = item.spec
        schema = dict(spec.input_schema) if spec.input_schema else {}
        schema.setdefault("type", "object")
        out: JSON = {"name": item.name, "description": spec.description, "inputSchema": schema}
        if spec.read_only is True:
            out["annotations"] = {"readOnlyHint": True}
        return out

    def _lookup(self, name: str) -> Exposed:
        item = self.table().get(name)
        if item is None:
            item = self.build().get(name)  # tools can appear after a login or a reconnect
        if item is None:
            hint = f" (or blocked by {self.policy.source})" if self.policy.restricts else ""
            raise RpcError(INVALID_PARAMS, f"unknown tool: {name}{hint}")
        return item

    def _authorize(self, tool: str, key: str, server: str, what: str) -> None:
        verdict = self.policy.classify(tool, [key, server] if server else [])
        if not verdict:
            raise RpcError(INVALID_PARAMS, f"{what} is blocked by {self.policy.source} ({verdict.reason})")

    def call_tool(self, params: JSON) -> JSON:
        name = params.get("name")
        arguments = params.get("arguments", {})  # only a missing field defaults
        if not isinstance(name, str):
            raise RpcError(INVALID_PARAMS, "tools/call needs a tool name")
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "arguments must be an object")
        item = self._lookup(name)
        self._authorize(item.spec.name, item.key, item.server, name)
        try:
            answer = call_retrying(self.backend, item.server, item.spec.name, arguments, item.profile)
        except ToolFailed as exc:
            return {"content": [{"type": "text", "text": exc.reason}], "isError": True}
        except Exception as exc:  # routing, worker and daemon failures are tool errors the agent can read
            return {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
        return {"content": content_blocks(answer), "isError": False}

    # -- resources --

    def list_resources(self) -> list[JSON]:
        out: list[JSON] = []
        owners: dict[str, tuple[str, str, str]] = {}
        for key, entry in self._entries(self.keys()):
            if not self.policy.classify("ListMcpResourcesTool", [key, entry.name]):
                self.log(f"resources of {key!r} are not listed: ListMcpResourcesTool is blocked by {self.policy.source}")
                continue
            try:
                answer = call_retrying(self.backend, "", "ListMcpResourcesTool", {"server": entry.name}, str(entry.profile.path))
            except Exception as exc:
                self.log(f"resources of {key!r} are unavailable: {exc}")
                continue
            for item in parse_resource_list(answer):
                uri = item["uri"]
                assert isinstance(uri, str)
                if uri in owners:
                    continue
                owners[uri] = (key, entry.name, str(entry.profile.path))
                out.append(item)
        with self._lock:
            self._resource_owner = owners
        return out

    def read_resource(self, params: JSON) -> JSON:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise RpcError(INVALID_PARAMS, "resources/read needs a uri")
        with self._lock:
            owner = self._resource_owner.get(uri)
        if owner is None:
            keys = self.keys()
            if len(keys) == 1:
                entries = self._entries(keys)
                owner = (keys[0], entries[0][1].name, str(entries[0][1].profile.path)) if entries else None
            else:
                self.list_resources()
                with self._lock:
                    owner = self._resource_owner.get(uri)
        if owner is None:
            raise RpcError(RESOURCE_NOT_FOUND, f"resource not found: {uri}", {"uri": uri})
        key, server, profile = owner
        self._authorize("ReadMcpResourceTool", key, server, f"reading {uri}")
        try:
            answer = call_retrying(self.backend, "", "ReadMcpResourceTool", {"server": server, "uri": uri}, profile)
        except ToolFailed as exc:
            raise RpcError(RESOURCE_NOT_FOUND, exc.reason, {"uri": uri}) from None
        return {"contents": resource_contents(uri, answer)}


def _error(rid: object, code: int, message: str, data: object = None) -> JSON:
    error: JSON = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": rid, "error": error}


def content_blocks(answer: Answer) -> list[JSON]:
    """MCP content for an answer: its text (unless empty while images exist) and one `image` block per image."""
    blocks: list[JSON] = []
    if str(answer) or not answer.images:
        blocks.append({"type": "text", "text": str(answer)})
    blocks.extend({"type": "image", "data": base64.b64encode(i.data).decode(), "mimeType": i.media_type} for i in answer.images)
    return blocks


def parse_resource_list(text: str) -> list[JSON]:
    """`ListMcpResourcesTool` output (a JSON array; a sentence when there is none) as MCP resources."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = data.get("resources", [])
    out: list[JSON] = []
    for raw in data if isinstance(data, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("uri"), str):
            continue
        item: JSON = {"uri": raw["uri"], "name": str(raw.get("name") or raw["uri"])}
        for key in ("title", "description", "mimeType", "size", "annotations"):
            if raw.get(key) is not None:
                item[key] = raw[key]
        out.append(item)
    return out


def resource_contents(uri: str, answer: Answer) -> list[JSON]:
    """`ReadMcpResourceTool` output as MCP resource contents: text and blob entries, plus images as blobs."""
    contents: list[JSON] = []
    try:
        data = json.loads(answer)
    except ValueError:
        data = None
    entries = data.get("contents") if isinstance(data, dict) else None
    if isinstance(entries, list):
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            entry: JSON = {"uri": str(raw.get("uri") or uri)}
            if raw.get("mimeType"):
                entry["mimeType"] = raw["mimeType"]
            if isinstance(raw.get("text"), str):
                entry["text"] = raw["text"]
            elif isinstance(raw.get("blob"), str):
                entry["blob"] = raw["blob"]
            else:
                entry["text"] = json.dumps({k: v for k, v in raw.items() if k not in ("uri", "mimeType")})
            contents.append(entry)
    elif str(answer) or not answer.images:
        contents.append({"uri": uri, "mimeType": "text/plain", "text": str(answer)})
    contents.extend({"uri": uri, "mimeType": i.media_type, "blob": base64.b64encode(i.data).decode()} for i in answer.images)
    return contents


# --- stdio ---------------------------------------------------------------------------------------------


def serve_stdio(proxy: Proxy, stdin: Iterable[bytes] | None = None, stdout: IO[bytes] | None = None, *, workers: int = 16) -> None:
    """Newline-delimited JSON-RPC on stdin/stdout until stdin closes. Requests run concurrently; each response is
    written as one line."""
    reader = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    write_lock = threading.Lock()

    def send(response: object) -> None:
        if response is None:
            return
        line = json.dumps(response, separators=(",", ":")).encode() + b"\n"
        with write_lock:
            out.write(line)
            out.flush()

    def run(payload: object) -> None:
        send(proxy.handle_payload(payload))

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cmcp-mcp") as pool:
        for raw in reader:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except ValueError as exc:
                send(_error(None, PARSE_ERROR, f"parse error: {exc}"))
                continue
            if isinstance(payload, dict) and "id" not in payload:
                run(payload)  # notifications in order, never queued behind slow calls
            else:
                pool.submit(run, payload)


# --- Streamable HTTP (loopback only) -----------------------------------------------------------------


def _is_loopback(host: str) -> bool:
    """Exactly `127.0.0.1` or `localhost` (no other 127/8 address, no IPv6, no other spelling)."""
    return host.lower() in LOOPBACK_NAMES


_LOOPBACK_HOST = r"(?:127\.0\.0\.1|localhost)"
_AUTHORITY = re.compile(rf"{_LOOPBACK_HOST}(?::(?P<port>[0-9]{{1,5}}))?", re.IGNORECASE)
_ORIGIN = re.compile(rf"https?://{_LOOPBACK_HOST}(?::(?P<port>[0-9]{{1,5}}))?", re.IGNORECASE)


def _port_ok(match: re.Match[str] | None) -> bool:
    return match is not None and (match.group("port") is None or 0 < int(match.group("port")) <= 65535)


def _host_ok(host: str) -> bool:
    """A `Host` header is accepted only as an entire loopback authority: `127.0.0.1` or `localhost`,
    optionally with `:PORT`. Anything else (suffixes, user info, other addresses) fails."""
    return _port_ok(_AUTHORITY.fullmatch(host))


def _origin_ok(origin: str) -> bool:
    """An `Origin` header is accepted only as a serialized http(s) origin of a loopback host (`scheme://host[:port]`,
    nothing more): `null`, opaque origins, user info, paths, queries, fragments and malformed ports fail."""
    return _port_ok(_ORIGIN.fullmatch(origin))


def parse_bind(spec: str) -> tuple[str, int]:
    """`127.0.0.1:8765`, `localhost:8765` or a bare port. Anything else (`0.0.0.0`, `::`, `::1`, `127.0.0.2`, a LAN
    address, another host name) raises ValueError. `localhost` binds `127.0.0.1`."""
    text = spec.strip()
    if text.isdigit():
        host, port_text = "127.0.0.1", text
    elif text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port_text = rest.removeprefix(":")
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep:
            host, port_text = text, ""
    if not host or not _is_loopback(host):
        raise ValueError(f"refusing to listen on {host or spec!r}: --http binds only loopback addresses "
                         "(127.0.0.1 or localhost), so no other machine can call your tools")
    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(f"--http needs HOST:PORT, got {spec!r}") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"port out of range: {port}")
    return ("127.0.0.1" if host.lower() == "localhost" else host), port


class _HttpServer(http.server.ThreadingHTTPServer):
    """Tracks accepted sockets, so `close_all` ends keep-alive connections as well as the listener."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, address: tuple[str, int], handler: type[http.server.BaseHTTPRequestHandler]):
        self._open: set[socket.socket] = set()
        self._open_lock = threading.Lock()
        self.closed = False
        super().__init__(address, handler)

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if isinstance(request, socket.socket):
            with self._open_lock:
                if self.closed:
                    self.shutdown_request(request)
                    return
                self._open.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        if isinstance(request, socket.socket):
            with self._open_lock:
                self._open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request: object, client_address: object) -> None:
        pass

    def close_all(self) -> None:
        with self._open_lock:
            self.closed = True
            sockets = list(self._open)
            self._open.clear()
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()


class HttpProxy:
    """Streamable HTTP on one loopback endpoint (`/mcp`). POST carries JSON-RPC and answers `application/json`;
    there is no server-initiated stream (GET gives 405). Sessions come from `initialize` (`Mcp-Session-Id`).
    Requests whose `Host` or `Origin` is not loopback are refused (DNS rebinding). With `token`, every request
    needs `Authorization: Bearer <token>`."""

    def __init__(self, proxy: Proxy, host: str = "127.0.0.1", port: int = 0, *, token: str | None = None, path: str = "/mcp"):
        if not _is_loopback(host):
            raise ValueError(f"refusing to listen on {host!r}: only 127.0.0.1 or localhost are allowed")
        host = "127.0.0.1"  # localhost is normalized; nothing else is accepted
        self.proxy = proxy
        self.token = token
        self.path = path
        self.sessions: dict[str, str] = {}  # session id -> negotiated protocol version (insertion-ordered)
        self._lock = threading.Lock()
        handler = self._handler()
        self.server = _HttpServer((host, port), handler)
        self.host = host
        self.port = int(self.server.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{self.path}"

    def start(self) -> HttpProxy:
        self._thread = threading.Thread(target=self.server.serve_forever, name="cmcp-mcp-http", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        self.server.serve_forever()

    def close(self) -> None:
        """Stop listening and end every accepted connection, so no request is served after this returns."""
        if self._thread is not None:  # shutdown() waits for a serve loop, so only stop one that runs
            self.server.shutdown()
        self.server.server_close()
        self.server.close_all()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 60

            def log_message(self, format: str, *args: object) -> None:
                pass

            def reply(self, code: int, body: object = None, headers: Mapping[str, str] | None = None) -> None:
                payload = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
                try:
                    self.send_response(code)
                    if body is not None:
                        self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    self.close_connection = True

            def reject(self, code: int, body: object, headers: Mapping[str, str] | None = None) -> None:
                self.close_connection = True
                self.reply(code, body, {**(headers or {}), "Connection": "close"})
                self.discard_body()

            def discard_body(self) -> None:
                """Take the sent body off the socket, unparsed. Closing over unread bytes resets the connection, and
                Windows then drops the reply that the client has not read yet. Limited in size and time."""
                try:
                    left = min(int(self.headers.get("Content-Length", "0")), MAX_DISCARD)
                    deadline = time.monotonic() + 1
                    self.connection.settimeout(1)
                    while left > 0 and time.monotonic() < deadline and (chunk := self.rfile.read1(left)):
                        left -= len(chunk)
                except ValueError, OSError:
                    pass

            def guard(self) -> bool:
                """Path, Host, Origin and token checks; False after an error reply. A rejected request's body is never
                parsed, so the reply closes the connection: the next request can never be parsed out of that body."""
                if urlsplit(self.path).path.rstrip("/") != outer.path.rstrip("/"):
                    self.reject(404, _error(None, INVALID_REQUEST, "not found"))
                    return False
                if outer.server.closed:
                    self.reject(503, _error(None, INTERNAL_ERROR, "shutting down"))
                    return False
                if not _host_ok((self.headers.get("Host") or "").strip()):
                    self.reject(403, _error(None, INVALID_REQUEST, "forbidden Host"))
                    return False
                origin = self.headers.get("Origin")
                if origin is not None and not _origin_ok(origin.strip()):
                    self.reject(403, _error(None, INVALID_REQUEST, "forbidden Origin"))
                    return False
                if outer.token is not None:
                    given = self.headers.get("Authorization") or ""
                    if not secrets.compare_digest(given.encode(), f"Bearer {outer.token}".encode()):
                        self.reject(401, _error(None, INVALID_REQUEST, "missing or wrong bearer token"),
                                   {"WWW-Authenticate": "Bearer"})
                        return False
                return True

            def session(self, payload: object) -> tuple[bool, str | None]:
                """(ok, session id) before dispatch: `initialize` (alone) opens a session; any other request must
                name a live one. An `MCP-Protocol-Version` header must be supported and match the session's."""
                header = self.headers.get("MCP-Protocol-Version")
                if header is not None and header not in PROTOCOL_VERSIONS:
                    self.reply(400, _error(None, INVALID_REQUEST, f"unsupported MCP-Protocol-Version {header!r} "
                                                                  f"(supported: {', '.join(PROTOCOL_VERSIONS)})"))
                    return False, None
                if isinstance(payload, dict) and payload.get("method") == "initialize":
                    return True, None
                sid = self.live_session()
                return sid is not None, sid

            def live_session(self) -> str | None:
                """The request's live session id, or None after an error reply: a missing id is 400, an unknown one
                404, and an `MCP-Protocol-Version` header that is unsupported or not the session's is 400. Nothing
                changes state before this passes."""
                header = self.headers.get("MCP-Protocol-Version")
                if header is not None and header not in PROTOCOL_VERSIONS:
                    self.reply(400, _error(None, INVALID_REQUEST, f"unsupported MCP-Protocol-Version {header!r} "
                                                                  f"(supported: {', '.join(PROTOCOL_VERSIONS)})"))
                    return None
                sid = self.headers.get("Mcp-Session-Id")
                if not sid:
                    self.reply(400, _error(None, INVALID_REQUEST, "missing Mcp-Session-Id (send initialize first)"))
                    return None
                with outer._lock:
                    version = outer.sessions.get(sid)
                if version is None:
                    self.reply(404, _error(None, INVALID_REQUEST, "unknown or expired session"))
                    return None
                if header is not None and header != version:
                    self.reply(400, _error(None, INVALID_REQUEST, f"MCP-Protocol-Version {header!r} does not match "
                                                                  f"the session's {version!r}"))
                    return None
                return sid

            def open_session(self, response: object) -> str | None:
                result = response.get("result") if isinstance(response, dict) else None
                version = result.get("protocolVersion") if isinstance(result, dict) else None
                if not isinstance(version, str):
                    return None  # initialize failed: no session
                sid = secrets.token_hex(16)
                with outer._lock:
                    outer.sessions[sid] = version
                    while len(outer.sessions) > MAX_SESSIONS:  # clients that never DELETE: drop the oldest
                        outer.sessions.pop(next(iter(outer.sessions)))
                return sid

            def do_POST(self) -> None:
                if not self.guard():
                    return
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    self.reject(413 if length > MAX_BODY else 411, _error(None, INVALID_REQUEST, "bad Content-Length"))
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                except ValueError as exc:
                    self.reply(400, _error(None, PARSE_ERROR, f"parse error: {exc}"))
                    return
                ok, sid = self.session(payload)
                if not ok:
                    return
                response = outer.proxy.handle_payload(payload)
                new_sid = self.open_session(response) if sid is None else None
                headers = {"Mcp-Session-Id": new_sid} if new_sid else None
                if response is None:
                    self.reply(202, None, headers)
                else:
                    self.reply(200, response, headers)

            def do_GET(self) -> None:
                if self.guard():
                    self.reply(405, _error(None, METHOD_NOT_FOUND, "no server-initiated stream; use POST"), {"Allow": "POST, DELETE"})

            def do_DELETE(self) -> None:
                if not self.guard():
                    return
                sid = self.live_session()
                if sid is None:
                    return
                with outer._lock:
                    known = outer.sessions.pop(sid, None) is not None
                self.reply(200 if known else 404, {} if known else _error(None, INVALID_REQUEST, "unknown session"))

        return Handler


def warm(proxy: Proxy) -> threading.Thread:
    """Discover tools in the background so the first `tools/list` answers from a warm worker."""
    def run() -> None:
        with contextlib.suppress(Exception):
            proxy.build()

    thread = threading.Thread(target=run, name="cmcp-mcp-warm", daemon=True)
    thread.start()
    return thread
