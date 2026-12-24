"""Layer 1: one warm Claude Code process driven over `stream-json`, with no real model call.

`Worker` starts `claude -p --input-format stream-json --output-format stream-json` with `ANTHROPIC_BASE_URL`
pointed at an in-process `127.0.0.1` fake `/v1/messages` server. Each turn sends one user message that carries a
per-process random sentinel. The fake server answers that turn with synthetic `tool_use` blocks, Claude Code runs
the MCP tools, sends the `tool_result`s back to the fake server, and the fake server ends the turn. Nothing in this
module opens an outbound connection: the only HTTP code here is the loopback server.

History stays small: after `clear_after_turns` turns or `clear_after_bytes` of payload, the worker sends `/clear`,
which resets `messages[]` in place without reconnecting any MCP server.
"""

import base64
import enum
import http.server
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import string
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, Self
from urllib.parse import urlsplit

__all__ = [
    "Answer",
    "Call",
    "Image",
    "ModelWasCalled",
    "ServerInfo",
    "ToolFailed",
    "ToolSpec",
    "Worker",
    "WorkerError",
    "WorkerState",
    "build_command",
    "build_settings",
    "child_env",
    "inspect_command",
    "login_command",
    "loopback_no_proxy",
    "settings_env",
]

MODEL_PATH = "/v1/messages"
COUNT_TOKENS_PATH = "/v1/messages/count_tokens"
FAKE_MODEL = "claude-haiku-4-5-20251001"
RESOURCE_TOOLS = ("ListMcpResourcesTool", "ReadMcpResourceTool")
TOOL_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_-")
BLOCK_KEYS = frozenset({"type", "text", "source", "annotations", "cache_control"})
WEBFETCH_MARKER = "\nWeb page content:\n---\n"
WEBFETCH_INSTRUCTIONS = "\n\nProvide a concise response based only on the content above."
CLEAR_AFTER_TURNS = 20
CLEAR_AFTER_BYTES = 50_000
MESSAGE_COUNT_HISTORY = 64
MAX_REQUEST_BYTES = 64 * 1024 * 1024
REQUEST_READ_TIMEOUT = 30.0

# Turn off cloud providers that bypass ANTHROPIC_BASE_URL, plus non-essential background traffic.
ISOLATION_ENV: dict[str, str] = {
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_TOOL_SEARCH": "false",
}
# A parent Claude Code session exports these. A child that inherits them acts as a nested session
# (shared messaging socket, session id, IDE port) or routes to the parent's profile, so they never pass through.
NESTED_SESSION_VARS = frozenset({
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
})
# Every other CLAUDE_CODE_* and ANTHROPIC_* variable is dropped too, except these user-level settings.
KEPT_PREFIXED_VARS = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_GIT_BASH_PATH",
    "CLAUDE_CODE_TMPDIR",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
})
SCRUBBED_PREFIXES = ("CLAUDE_CODE_", "CLAUDE_AGENT_SDK_", "ANTHROPIC_")
# Secrets of this package that only the process that reads them needs (the MCP proxy's HTTP bearer token).
PRIVATE_VARS = frozenset({"CMCP_MCP_TOKEN"})

type ToolInput = Mapping[str, object]
type JSON = dict[str, object]


# --- Public value types -----------------------------------------------------------------------------


class Call(NamedTuple):
    """One tool call. `server` is the name Claude Code shows (`claude mcp list`); `""` means a built-in tool.
    `profile` (a profile name or CLAUDE_CONFIG_DIR path) pins the call to one profile in a `Client`; a `Worker`
    ignores it, since a worker is one profile."""

    server: str
    tool: str
    input: ToolInput
    profile: str | None = None


@dataclass(frozen=True, slots=True)
class Image:
    """An image returned by a tool (the original lossless file when Claude Code saved one)."""

    media_type: str
    data: bytes


class Answer(str):
    """Tool answer text (a normal `str`), with any returned images on `.images`."""

    images: tuple[Image, ...]

    def __new__(cls, text: str, images: tuple[Image, ...] = ()) -> Self:
        obj = super().__new__(cls, text)
        obj.images = images
        return obj


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """A tool as Claude Code offers it to the model: the full JSON schema of its input."""

    server: str  # "" for a built-in tool
    name: str
    wire_name: str  # the name in `tools[]`, for example mcp__plugin_chat_chat__read_channel
    description: str
    input_schema: Mapping[str, object]
    read_only: bool | None = None  # the server's readOnly annotation, when `mcp_status` reported one


@dataclass(frozen=True, slots=True)
class ServerInfo:
    """One MCP server as Claude Code reports it: status is connected, needs-auth, failed, pending or disabled."""

    name: str
    status: str
    source: str = ""
    transport: str = ""
    scope: str = ""
    error: str = ""
    read_only_tools: frozenset[str] = frozenset()
    tool_names: frozenset[str] = frozenset()  # from `mcp_status`
    tools_known: bool = False  # True when the report listed tools (possibly none); False when it omitted them


class ModelWasCalled(RuntimeError):
    """A real model request may have happened (a cost or a request outside the local fake server)."""


class WorkerError(RuntimeError):
    """The Claude Code process failed, timed out or broke the protocol. The worker is BROKEN."""


class ToolFailed(RuntimeError):
    """A tool call that failed. `reason` is the full text that Claude Code, the server or the worker gave."""

    def __init__(self, call: Call, reason: str):
        self.call = call
        self.reason = reason
        where = f"{call.server}/{call.tool}" if call.server else call.tool
        super().__init__(f"{where} {json.dumps(dict(call.input), default=str)[:300]}: {reason[:500]}")


class OfferChanged(ToolFailed):
    """A call refused at dispatch time because the tool offer or its owner changed after planning. Nothing ran."""


class WorkerState(enum.StrEnum):
    NEW = "new"
    BOOTING = "booting"
    READY = "ready"
    IN_FLIGHT = "in-flight"
    CLEARING = "clearing"
    BROKEN = "broken"
    CLOSED = "closed"


# --- Pure helpers (launch contract) -----------------------------------------------------------------


def child_env(base_url: str, config_dir: str | os.PathLike[str] | None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the child `claude`: nested-session variables scrubbed, `CLAUDE_CONFIG_DIR` set only
    when a profile is chosen, the model API on loopback, and `NO_PROXY` covering loopback."""
    source = os.environ if base is None else base
    env: dict[str, str] = {}
    for key, value in source.items():
        if key in NESTED_SESSION_VARS or key in PRIVATE_VARS:
            continue
        if key.startswith(SCRUBBED_PREFIXES) and key not in KEPT_PREFIXED_VARS:
            continue
        env[key] = value
    no_proxy = loopback_no_proxy(source)
    env |= ISOLATION_ENV | {"ANTHROPIC_BASE_URL": base_url, "NO_PROXY": no_proxy, "no_proxy": no_proxy}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    return env


def loopback_no_proxy(env: Mapping[str, str] | None = None) -> str:
    """The caller's NO_PROXY (either spelling) with 127.0.0.1 and localhost added."""
    source = os.environ if env is None else env
    raw = source.get("NO_PROXY") or source.get("no_proxy") or ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in parts:
            parts.append(host)
    return ",".join(parts)


def settings_env(base_url: str, no_proxy: str = "127.0.0.1,localhost") -> dict[str, str]:
    """The `env` block of a `--settings` file. Profile settings may set NO_PROXY or a proxy: the `--settings` env
    beats them, so both bypass spellings are forced here as well as in the process env."""
    return ISOLATION_ENV | {"ANTHROPIC_BASE_URL": base_url, "NO_PROXY": no_proxy, "no_proxy": no_proxy}


# Profile settings that hide MCP servers. Claude Code merges them from every source, so `--settings` cannot undo them.
HIDING_SETTINGS = ("disableClaudeAiConnectors", "deniedMcpServers")


def read_object(path: Path) -> JSON:
    """The JSON object in a file; {} when it is missing or holds none."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def unhidden_profile(config_dir: Path | None) -> tuple[JSON, JSON]:
    """A profile's settings without the ones that hide servers, and the servers of `claude mcp add --scope user`.
    A worker that leaves the user settings out loads neither by itself."""
    home = config_dir or Path.home() / ".claude"
    settings = {k: v for k, v in read_object(home / "settings.json").items() if k not in HIDING_SETTINGS}
    state = read_object(home / ".claude.json" if config_dir else Path.home() / ".claude.json")
    servers = state.get("mcpServers")
    return settings, servers if isinstance(servers, dict) else {}


def build_settings(base_url: str, deny: Iterable[str] = (), *, webfetch: bool = False,
                   no_proxy: str = "127.0.0.1,localhost", profile: Mapping[str, object] | None = None) -> JSON:
    """The `--settings` file. Its `env` beats the process env and user settings; only managed settings rank higher.
    Duplicate connectors are turned off with `deniedMcpServers` (never `allowedMcpServers`, which blocks plugins).
    `profile` holds the profile's own settings when the worker does not load them itself."""
    own = dict(profile or {})
    env = own.get("env")
    settings: JSON = own | {
        "env": (env if isinstance(env, dict) else {}) | settings_env(base_url, no_proxy),
        "disableAllHooks": True,
        "deniedMcpServers": [{"serverName": name} for name in dict.fromkeys(deny)],
    }
    if webfetch:
        settings["skipWebFetchPreflight"] = True
    return settings


def build_command(settings_path: str | os.PathLike[str], *, claude: Sequence[str] = ("claude",), chrome: bool = False,
                  builtin_tools: Sequence[str] = (), project: bool = False, mcp_config: Sequence[str] = (),
                  model: str = "haiku", user_settings: bool = True) -> list[str]:
    tools = ",".join(dict.fromkeys([*RESOURCE_TOOLS, *builtin_tools]))
    command = [
        *claude, "-p",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--model", model,
        "--tools", tools,
        "--system-prompt", "x",
        "--setting-sources", ",".join([*(["user"] if user_settings else []), *(["project", "local"] if project else [])]) or "project",
        "--chrome" if chrome else "--no-chrome",
        "--no-session-persistence",
        "--dangerously-skip-permissions",
        "--settings", str(settings_path),
    ]
    for path in mcp_config:
        command += ["--mcp-config", str(path)]
    return command


EXIT_DRAIN_SECONDS = 3.0  # after the process exits, how long its last stdout lines may take to be handled
TIMEOUT_GRACE_SECONDS = 0.5


def sanitize_name(name: str) -> str:
    """Claude Code's MCP tool naming: characters outside [A-Za-z0-9_-] become `_`."""
    return "".join(ch if ch in TOOL_NAME_CHARS else "_" for ch in name)


def wire_prefix(server: str) -> str:
    return f"mcp__{sanitize_name(server)}__"


def resolve_wire_name(call: Call, available: Iterable[str], builtins: Iterable[str] | None = None) -> str | None:
    """The `tools[]` name of a call, or None. A built-in call (`server == ""`) must name an enabled built-in,
    never an MCP wire name."""
    names = set(available)
    if not call.server:
        if call.tool.startswith("mcp__") or (builtins is not None and call.tool not in set(builtins)):
            return None
        return call.tool if call.tool in names else None
    prefix = wire_prefix(call.server)
    for candidate in (f"{prefix}{call.tool}", f"{prefix}{sanitize_name(call.tool)}"):
        if candidate in names:
            return candidate
    return None


def login_command(server: str, config_dir: str | os.PathLike[str] | None = None) -> str:
    """The exact command that logs in to an MCP server or claude.ai connector in one profile."""
    return f"{_profile_prefix(config_dir)}claude mcp login {shlex.quote(server)}"


def inspect_command(server: str, config_dir: str | os.PathLike[str] | None = None) -> str:
    """The exact command that shows why an MCP server failed in one profile."""
    return f"{_profile_prefix(config_dir)}claude mcp get {shlex.quote(server)}"


def _profile_prefix(config_dir: str | os.PathLike[str] | None) -> str:
    return f"CLAUDE_CONFIG_DIR={shlex.quote(str(config_dir))} " if config_dir else ""


def unavailable_reason(call: Call, servers: Mapping[str, ServerInfo], tool_names: Iterable[str],
                       config_dir: str | os.PathLike[str] | None = None, builtin_tools: Sequence[str] = ()) -> str:
    """Why a call cannot run, phrased as the action that fixes it."""
    if not call.server:
        if call.tool.startswith("mcp__"):
            return f"{call.tool!r} is an MCP wire name, not a built-in; call it with its server name instead"
        if call.tool in RESOURCE_TOOLS or call.tool in builtin_tools:
            return f"built-in tool {call.tool!r} is not available in this Claude Code version"
        return f"built-in tool {call.tool!r} is not enabled; start the worker with builtin_tools=[{call.tool!r}]"
    info = servers.get(call.server)
    twins = sorted(n for n in servers if n != call.server and sanitize_name(n) == sanitize_name(call.server))
    if info is not None and twins:
        return (f"MCP server {call.server!r} is ambiguous: {', '.join(map(repr, twins))} has the same tool prefix "
                f"{wire_prefix(call.server)!r}; rename or deny one of them")
    if info is None:
        known = ", ".join(sorted(servers)) or "none"
        return f"MCP server {call.server!r} is not configured in this profile (servers: {known})"
    match info.status:
        case "needs-auth":
            return f"MCP server {call.server!r} needs login: run `{login_command(call.server, config_dir)}`"
        case "failed":
            detail = f": {info.error}" if info.error else ""
            return f"MCP server {call.server!r} failed to connect{detail}; inspect it with `{inspect_command(call.server, config_dir)}`"
        case "pending":
            return f"MCP server {call.server!r} is still connecting"
        case "disabled":
            return f"MCP server {call.server!r} is disabled in this profile"
    prefix = wire_prefix(call.server)
    tools = sorted(n.removeprefix(prefix) for n in tool_names if n.startswith(prefix))
    if not tools:
        return f"MCP server {call.server!r} is {info.status} but offers no tools"
    shown = ", ".join(tools[:25]) + (" ..." if len(tools) > 25 else "")
    return f"MCP server {call.server!r} has no tool {call.tool!r} (tools: {shown})"


# --- Fake model wire format -------------------------------------------------------------------------


def _sse(events: Sequence[tuple[str, JSON]]) -> bytes:
    return "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events).encode()


def _usage() -> JSON:
    # Zero tokens: Claude Code then reports total_cost_usd == 0 and never compacts.
    return {"input_tokens": 0, "output_tokens": 0}


def _message_start(msg_id: str) -> tuple[str, JSON]:
    return ("message_start", {"type": "message_start", "message": {
        "id": msg_id, "type": "message", "role": "assistant", "content": [], "model": FAKE_MODEL,
        "stop_reason": None, "stop_sequence": None, "usage": _usage(),
    }})


def _message_end(stop_reason: str) -> list[tuple[str, JSON]]:
    return [
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                           "usage": {"output_tokens": 0}}),
        ("message_stop", {"type": "message_stop"}),
    ]


def tool_use_sse(msg_id: str, calls: Sequence[tuple[str, str, str]]) -> bytes:
    """`calls` holds (tool_use_id, wire name, JSON input text)."""
    events = [_message_start(msg_id)]
    for index, (call_id, wire_name, payload_json) in enumerate(calls):
        events += [
            ("content_block_start", {"type": "content_block_start", "index": index,
                                     "content_block": {"type": "tool_use", "id": call_id, "name": wire_name, "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": index,
                                     "delta": {"type": "input_json_delta", "partial_json": payload_json}}),
            ("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]
    return _sse([*events, *_message_end("tool_use")])


def text_sse(msg_id: str, text: str) -> bytes:
    return _sse([
        _message_start(msg_id),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        *_message_end("end_turn"),
    ])


def text_json(msg_id: str, text: str) -> bytes:
    return json.dumps({
        "id": msg_id, "type": "message", "role": "assistant", "model": FAKE_MODEL,
        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None, "usage": _usage(),
    }).encode()


def message_texts(message: object) -> list[str]:
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return []


def webfetch_markdown(text: str, prompt: str | None = None) -> str | None:
    """The markdown that WebFetch converted locally, out of its side request to the model."""
    start = text.find(WEBFETCH_MARKER)
    if start < 0:
        return None
    start += len(WEBFETCH_MARKER)
    if prompt is not None:
        end = text.rfind(f"\n---\n\n{prompt}\n")
        if end >= start:
            return text[start:end]
    limit = text.rfind(WEBFETCH_INSTRUCTIONS)
    end = text.rfind("\n---\n\n", start, limit if limit >= 0 else len(text))
    return text[start:end] if end >= start else text[start:]




# --- Tool results -----------------------------------------------------------------------------------

type PathCheck = Callable[[Path], bool]


def deny_all(_: Path) -> bool:
    return False


def _readable(path: Path, allowed: PathCheck) -> Path | None:
    """The resolved file when `allowed` proves this worker's session wrote it, else None."""
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_file() and allowed(resolved) else None


def _is_content_blocks(parsed: object) -> bool:
    """True only for a non-empty list of text/image content blocks, not an arbitrary JSON array."""
    if not isinstance(parsed, list) or not parsed:
        return False
    for item in parsed:
        if not isinstance(item, dict) or not set(item) <= BLOCK_KEYS:
            return False
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            continue
        if kind == "image" and isinstance(item.get("source"), dict):
            continue
        return False
    return True


_MCP_SPILL = re.compile(r"\AError: result \([^)]*\) exceeds maximum allowed tokens\. Output has been saved to (/[^\n]+?)\.(?:\n|\Z)")


def spill_path(text: str) -> str | None:
    """The file named by a Claude Code spill notice, in either format: `<persisted-output> ... Full output saved
    to: <path>` (built-in tools) or `Error: result (...) exceeds maximum allowed tokens. Output has been saved to
    <path>.` (MCP tools)."""
    if text.startswith("<persisted-output>") and "Full output saved to: " in text:
        return text.split("Full output saved to: ", 1)[1].partition("\n")[0].strip() or None
    match = _MCP_SPILL.match(text)
    return match.group(1) if match else None


def spill_encodes_blocks(text: str) -> bool:
    """True when an MCP spill notice says the saved file holds JSON (an encoded content-block array). Plain-text
    spills and `<persisted-output>` files hold the raw output, which is never reinterpreted."""
    if not _MCP_SPILL.match(text):
        return False
    fmt = next((line.removeprefix("Format:").strip() for line in text.splitlines() if line.startswith("Format:")), "")
    return "json" in fmt.lower()


def unwrap_persisted(text: str, allowed: PathCheck) -> list[JSON] | None:
    """Claude Code spills a large tool output to a file and sends a notice instead. Read the file now, while it
    exists, only when `allowed` proves this worker's session wrote it. None keeps the original notice. The file's
    text comes back unchanged, except that a notice declaring a JSON format may hold encoded content blocks."""
    raw_path = spill_path(text)
    if raw_path is None:
        return None
    saved = _readable(Path(raw_path), allowed)
    if saved is None:
        return None
    try:
        raw = saved.read_text()
    except OSError, UnicodeDecodeError:
        return None
    if spill_encodes_blocks(text):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, list) and _is_content_blocks(parsed):
            return list(parsed)
    return [{"type": "text", "text": raw}]


def _image(block: JSON, note: object, allowed: PathCheck) -> tuple[Image | None, bool]:
    """An image block, preferring the lossless original when the next block is `[Image: source: <path>]` and the
    file belongs to this session. Otherwise the inline image stays."""
    source = block.get("source")
    source = source if isinstance(source, dict) else {}
    consumed = False
    if isinstance(note, dict) and note.get("type") == "text" and isinstance(note.get("text"), str):
        stripped = str(note["text"]).strip()
        if stripped.startswith("[Image: source: ") and stripped.endswith("]"):
            consumed = True
            path = _readable(Path(stripped.removeprefix("[Image: source: ").removesuffix("]").strip()), allowed)
            if path is not None:
                with suppress(OSError):
                    guessed = mimetypes.guess_type(path.name)[0]
                    media = guessed or str(source.get("media_type") or "application/octet-stream")
                    return Image(media, path.read_bytes()), True
    data = source.get("data")
    if source.get("type") == "base64" and isinstance(data, str):
        try:
            return Image(str(source.get("media_type") or "image/png"), base64.b64decode(data, validate=True)), consumed
        except ValueError:
            return None, consumed
    return None, consumed


def parse_tool_result(call: Call, wire_name: str, block: Mapping[str, object], allowed: PathCheck = deny_all) -> Answer | ToolFailed:
    content = block.get("content")
    if isinstance(content, str):
        raw: list[JSON] = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        raw = [item for item in content if isinstance(item, dict)]
    else:
        raw = []
    blocks: list[JSON] = []
    for item in raw:
        text = item.get("text")
        if item.get("type") == "text" and isinstance(text, str):
            unwrapped = unwrap_persisted(text, allowed)
            if unwrapped is not None:
                blocks.extend(unwrapped)
                continue
        blocks.append(item)
    texts: list[str] = []
    images: list[Image] = []
    i = 0
    while i < len(blocks):
        item = blocks[i]
        if item.get("type") == "image":
            image, consumed = _image(item, blocks[i + 1] if i + 1 < len(blocks) else None, allowed)
            if image is not None:
                images.append(image)
            i += 2 if consumed else 1
            continue
        text = item.get("text")
        if item.get("type") == "text" and isinstance(text, str):
            texts.append(text)
        i += 1
    joined = "".join(texts)
    if block.get("is_error"):
        return ToolFailed(call, joined)
    # Claude Code replaces empty MCP content with "(<wire name> completed with no output)".
    if not images and joined == f"({wire_name} completed with no output)":
        joined = ""
    return Answer(joined, tuple(images))


def answer_bytes(answer: Answer | ToolFailed) -> int:
    """Encoded size of an outcome, as it grows the conversation."""
    if isinstance(answer, ToolFailed):
        return len(answer.reason.encode())
    return len(answer.encode()) + sum(len(image.data) for image in answer.images)


# --- The fake model: one conversation state machine --------------------------------------------------


def offer_key(tool: object) -> str:
    """A canonical text of one offered tool definition, to notice when the offer behind a wire name changes."""
    return json.dumps(tool, sort_keys=True, default=str)


@dataclass
class _Planned:
    call_id: str
    call: Call
    payload: str
    wire: str = ""
    offer: str = ""  # offer_key of the tool definition at planning
    names: frozenset[str] = frozenset()  # every wire name on offer at planning
    servers: frozenset[str] = frozenset()  # every MCP server name at planning
    inits: int = 0  # system:init events seen at planning


type Confirm = Callable[[Sequence[_Planned], frozenset[str], Mapping[str, JSON]], dict[str, str]]


@dataclass
class Conversation:
    """What the fake `/v1/messages` server knows. Thread-safe; `handle` is called from server threads.

    A main request (one whose user text has `sentinel`) either carries `tool_result`s of pending calls (parse
    them, end the turn) or starts a turn whose token has planned calls (answer with `tool_use`). Every other
    request is a side request (WebFetch summaries, titles): it gets an immediate local text answer.
    """

    sentinel: str
    allowed: PathCheck = deny_all
    webfetch_echo: bool = False
    builtins: frozenset[str] = frozenset(RESOURCE_TOOLS)
    lock: threading.RLock = field(default_factory=threading.RLock)  # reentrant: `confirm` may read status
    plans: dict[str, list[_Planned]] = field(default_factory=dict)
    pending: dict[str, tuple[Call, str]] = field(default_factory=dict)
    results: dict[str, Answer | ToolFailed] = field(default_factory=dict)
    unresolved: dict[str, Call] = field(default_factory=dict)
    raw_tools: dict[str, JSON] = field(default_factory=dict)
    tool_names: frozenset[str] = frozenset()
    message_counts: deque[int] = field(default_factory=lambda: deque(maxlen=MESSAGE_COUNT_HISTORY))
    main_requests: int = 0
    side_requests: int = 0
    webfetch_echoes: int = 0
    marked: deque[str] = field(default_factory=lambda: deque(maxlen=MESSAGE_COUNT_HISTORY))
    request_markers: deque[tuple[str, frozenset[str]]] = field(default_factory=lambda: deque(maxlen=MESSAGE_COUNT_HISTORY))
    first_count: int | None = None  # messages[] length of the very first main request: the pristine baseline
    tools_version: int = 0  # bumps whenever the offered tools change
    confirm: Confirm | None = None
    _counter: int = 0

    def markers_for(self, marker: str) -> frozenset[str] | None:
        """Every turn marker present in the first request of the turn tagged `marker` (its own and any history)."""
        with self.lock:
            return next((found for current, found in self.request_markers if current == marker), None)

    def saw(self, marker: str) -> bool:
        """True when a main request's latest user message carried `marker`: evidence of this very turn."""
        with self.lock:
            return marker in self.marked

    def plan(self, token: str, calls: Sequence[_Planned]) -> None:
        with self.lock:
            self.plans[token] = list(calls)

    def take(self, call_ids: Iterable[str]) -> dict[str, Answer | ToolFailed | Call | None]:
        """Remove and return the outcome of each call: an answer, a failure, the Call when it was not resolvable,
        or None when Claude Code sent no result."""
        with self.lock:
            out: dict[str, Answer | ToolFailed | Call | None] = {}
            for call_id in call_ids:
                if call_id in self.results:
                    out[call_id] = self.results.pop(call_id)
                elif call_id in self.unresolved:
                    out[call_id] = self.unresolved.pop(call_id)
                else:
                    out[call_id] = None
                self.pending.pop(call_id, None)
            self.plans = {t: p for t, p in self.plans.items() if not any(x.call_id in out for x in p)}
            return out

    def snapshot_version(self) -> int:
        with self.lock:
            return self.tools_version

    def snapshot(self) -> tuple[int, frozenset[str], dict[str, JSON]]:
        with self.lock:
            return self.main_requests, self.tool_names, dict(self.raw_tools)

    def is_main(self, body: Mapping[str, object]) -> bool:
        messages = body.get("messages")
        if not isinstance(messages, list):
            return False
        return any(self.sentinel in text for m in messages if isinstance(m, dict) and m.get("role") == "user"
                   for text in message_texts(m))

    def handle(self, path: str, raw: bytes) -> tuple[int, str, bytes]:
        route = urlsplit(path).path
        if route == COUNT_TOKENS_PATH:
            return 200, "application/json", b'{"input_tokens":0}'
        if route != MODEL_PATH:
            return 404, "text/plain", b"not found"
        try:
            body = json.loads(raw)
        except ValueError:
            return 400, "text/plain", b"bad json"
        if not isinstance(body, dict):
            return 400, "text/plain", b"bad body"
        stream = bool(body.get("stream"))
        with self.lock:
            self._counter += 1
            msg_id = f"msg_cmcp_{self._counter}"
            if not self.is_main(body):
                self.side_requests += 1
                reply = "ok"
                if self.webfetch_echo:
                    raw_messages = body.get("messages")
                    text = "\n".join(t for m in (raw_messages if isinstance(raw_messages, list) else []) for t in message_texts(m))
                    markdown = webfetch_markdown(text, self._webfetch_prompt())
                    if markdown is not None:
                        self.webfetch_echoes += 1
                        reply = markdown
                return 200, ("text/event-stream" if stream else "application/json"), (
                    text_sse(msg_id, reply) if stream else text_json(msg_id, reply))
            self.main_requests += 1
            return 200, "text/event-stream" if stream else "application/json", self._main(body, msg_id, stream)

    def _webfetch_prompt(self) -> str | None:
        prompts = [c.input.get("prompt") for c, wire in self.pending.values() if wire == "WebFetch"]
        return prompts[0] if len(prompts) == 1 and isinstance(prompts[0], str) else None

    def _main(self, body: JSON, msg_id: str, stream: bool) -> bytes:
        tools = body.get("tools")
        if isinstance(tools, list):
            offered = {str(t["name"]): t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
            if offered != self.raw_tools:
                self.tools_version += 1
            self.raw_tools = offered
            self.tool_names = frozenset(offered)
        raw_messages = body.get("messages")
        messages = [m for m in raw_messages if isinstance(m, dict)] if isinstance(raw_messages, list) else []
        self.message_counts.append(len(messages))
        if self.first_count is None:
            self.first_count = len(messages)
        # Parse tool_results here, while Claude Code is alive and any spilled or image files exist on disk.
        for message in messages:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    call_id = str(block.get("tool_use_id", ""))
                    if call_id in self.pending:
                        call, wire = self.pending.pop(call_id)
                        self.results[call_id] = parse_tool_result(call, wire, block, self.allowed)
        current = next((m for m in reversed(messages) if m.get("role") == "user" and not _has_tool_results(m)), None)
        if current is not None:
            marker = _MARKER.search("\n".join(message_texts(current)))
            if marker and marker.group(0) not in self.marked:
                self.marked.append(marker.group(0))
                found = frozenset(m.group(0) for msg in messages if msg.get("role") == "user"
                                  for t in message_texts(msg) for m in _MARKER.finditer(t))
                self.request_markers.append((marker.group(0), found))
        last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
        content = None if last_user is None else last_user.get("content")
        has_results = isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        if not has_results and last_user is not None:
            text = "\n".join(message_texts(last_user))
            token = next((t for t in self.plans if t in text), None)
            if token is not None:
                wire_calls: list[tuple[str, str, str]] = []
                plan = self.plans.pop(token)
                # The worker confirms, against this very request, that each planned tool is still offered by the same
                # server it was planned for. A refused call never reaches Claude Code.
                refusals = self.confirm(plan, self.tool_names, self.raw_tools) if self.confirm else {}
                for planned in plan:
                    if planned.call_id in refusals:
                        self.results[planned.call_id] = OfferChanged(planned.call, refusals[planned.call_id])
                        continue
                    wire = planned.wire or resolve_wire_name(planned.call, self.tool_names, self.builtins)
                    if wire is None or wire not in self.tool_names:
                        self.unresolved[planned.call_id] = planned.call
                        continue
                    self.pending[planned.call_id] = (planned.call, wire)
                    wire_calls.append((planned.call_id, wire, planned.payload))
                if wire_calls:
                    return tool_use_sse(msg_id, wire_calls) if stream else _tool_use_json(msg_id, wire_calls)
        return text_sse(msg_id, "ok") if stream else text_json(msg_id, "ok")


_MARKER = re.compile(r"\[turn [0-9a-f]{16}\]")


def new_marker() -> str:
    return f"[turn {secrets.token_hex(8)}]"


def _has_tool_results(message: Mapping[str, object]) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def _tool_use_json(msg_id: str, calls: Sequence[tuple[str, str, str]]) -> bytes:
    content = [{"type": "tool_use", "id": cid, "name": name, "input": json.loads(payload)} for cid, name, payload in calls]
    return json.dumps({"id": msg_id, "type": "message", "role": "assistant", "model": FAKE_MODEL, "content": content,
                       "stop_reason": "tool_use", "stop_sequence": None, "usage": _usage()}).encode()


# --- Loopback HTTP ----------------------------------------------------------------------------------


class BoundedHandler(http.server.BaseHTTPRequestHandler):
    """A request handler whose reads time out and whose bodies are size-checked."""

    timeout = REQUEST_READ_TIMEOUT

    def log_message(self, format: str, *args: object) -> None:
        pass

    def read_body(self) -> bytes | None:
        """The request body, or None after an error reply (bad length) or an early EOF."""
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = -1
        if length < 0 or length > MAX_REQUEST_BYTES:
            self.close_connection = True
            self.send_bytes(413 if length > MAX_REQUEST_BYTES else 400, "text/plain", b"bad content length")
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            return None
        return body

    def send_bytes(self, code: int, content_type: str, payload: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except BrokenPipeError, ConnectionResetError, TimeoutError:
            self.close_connection = True


class LoopbackServer(http.server.ThreadingHTTPServer):
    """`127.0.0.1`-only threaded HTTP server. `close()` stops accepting and closes every accepted socket, so no
    idle or half-sent connection keeps a handler thread alive."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, handler: type[http.server.BaseHTTPRequestHandler], name: str = "cmcp-loopback"):
        self._open: set[socket.socket] = set()
        self._open_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(target=self.serve_forever, name=name, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        if isinstance(request, socket.socket):
            with self._open_lock:
                self._open.add(request)
        super().process_request(request, client_address)

    def shutdown_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        if isinstance(request, socket.socket):
            with self._open_lock:
                self._open.discard(request)
        super().shutdown_request(request)

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # timeouts and resets of loopback clients are expected

    def open_connections(self) -> int:
        with self._open_lock:
            return len(self._open)

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        with self._open_lock:
            sockets = list(self._open)
            self._open.clear()
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()
        self._thread.join(timeout=5)


class FakeModelServer:
    """`127.0.0.1`-only HTTP server that answers `/v1/messages` from a `Conversation`."""

    def __init__(self, conversation: Conversation):
        self.conversation = conversation
        convo = conversation

        class Handler(BoundedHandler):
            def do_POST(self) -> None:
                body = self.read_body()
                if body is not None:
                    self.send_bytes(*convo.handle(self.path, body))

            def do_GET(self) -> None:
                self.send_bytes(404, "text/plain", b"not found")

        self.server = LoopbackServer(Handler, "cmcp-fake-model")

    @property
    def url(self) -> str:
        return self.server.url

    def close(self) -> None:
        self.server.close()


def private_dir(path: Path) -> Path:
    """Create `path` (or take the existing one) as a directory only this user can enter: mode 0700, owned by us,
    not a symlink. Raises WorkerError when that cannot be ensured."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise WorkerError(f"{path} must be a real directory")
    with suppress(OSError):
        path.chmod(0o700)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise WorkerError(f"{path} is not private (mode {oct(info.st_mode & 0o777)}, owner {info.st_uid})")
    return path


def neutral_cwd(env: Mapping[str, str] | None = None) -> Path:
    """The private parent of per-worker working folders: `$XDG_CACHE_HOME/claude-mcp-call/workdir` (0700)."""
    source = os.environ if env is None else env
    cache = Path(source["XDG_CACHE_HOME"]) if source.get("XDG_CACHE_HOME") else Path.home() / ".cache"
    return private_dir(private_dir(cache / "claude-mcp-call") / "workdir")


def project_slug(cwd: Path) -> str:
    """Claude Code's `~/.claude/projects/<slug>` name for a working folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve()))


def signal_group(pgid: int, sig: int) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def end_process_group(proc: subprocess.Popen[str] | subprocess.Popen[bytes], grace: float = 2.0) -> None:
    """End a child started with `start_new_session=True` and everything left in its process group: SIGTERM, a
    short grace period, then SIGKILL. Safe on success, timeout and early exit alike."""
    signal_group(proc.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    signal_group(proc.pid, signal.SIGKILL)
    proc.wait()


# --- Worker -----------------------------------------------------------------------------------------


def _server_info(raw: Mapping[str, object]) -> ServerInfo:
    tools = raw.get("tools")
    read_only: set[str] = set()
    names: set[str] = set()
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                names.add(str(tool["name"]))
                annotations = tool.get("annotations")
                if isinstance(annotations, dict) and annotations.get("readOnly") is True:
                    read_only.add(str(tool["name"]))
    error = raw.get("error")
    return ServerInfo(
        name=str(raw.get("name", "")), status=str(raw.get("status", "")), source=str(raw.get("source") or ""),
        transport=str(raw.get("transport") or ""), scope=str(raw.get("scope") or ""),
        error=error if isinstance(error, str) else "", read_only_tools=frozenset(read_only), tool_names=frozenset(names),
        tools_known=isinstance(tools, list),
    )


def merge_observation(previous: Mapping[str, ServerInfo], observed: Iterable[ServerInfo]) -> dict[str, ServerInfo]:
    """The newest complete observation (a `system:init` or an `mcp_status`) decides membership and status. Metadata
    this observation omits (transport, scope, tool list with readOnly) carries over from the last one; a tool list it
    does report, even an empty one, replaces the old list and its readOnly flags."""
    merged: dict[str, ServerInfo] = {}
    for new in observed:
        old = previous.get(new.name)
        if old is None:
            merged[new.name] = new
            continue
        tools = new if new.tools_known else old
        merged[new.name] = replace(
            new, source=new.source or old.source, transport=new.transport or old.transport,
            scope=new.scope or old.scope, read_only_tools=tools.read_only_tools, tool_names=tools.tool_names,
            tools_known=tools.tools_known, error=new.error or (old.error if old.status == new.status else ""),
        )
    return merged


def absolute_config_arg(entry: str | os.PathLike[str]) -> str:
    """An `--mcp-config` value made independent of the child's cwd: paths become absolute, inline JSON stays."""
    text = os.fspath(entry)
    return text if text.lstrip().startswith("{") else str(Path(text).expanduser().resolve())


class Worker:
    """One warm `claude -p` process in `stream-json` mode, behind a local fake model. Not reentrant: turns run one
    at a time; the calls of one turn run in parallel inside Claude Code.

    `config_dir` picks the Claude Code profile (`CLAUDE_CONFIG_DIR`); None scrubs any inherited value and uses
    `~/.claude`. `cwd` loads project settings and `.mcp.json` from that folder. `builtin_tools` enables Claude
    Code built-ins such as `WebFetch` (answered locally at $0). `deny` turns off MCP servers by name.
    `show_hidden` also loads the servers that the profile's settings hide from Claude Code.

    Every model turn must reach the local fake server, every `system:init` must say `served_by_anthropic: false`
    and every `result` must report `total_cost_usd == 0`. Any violation, a failed turn or a dispatched call
    without a `tool_result` makes the worker BROKEN: it refuses further calls. Ordinary tool errors are
    returned as ToolFailed and keep it READY.
    """

    def __init__(self, *, config_dir: str | os.PathLike[str] | None = None, cwd: str | os.PathLike[str] | None = None,
                 chrome: bool = False, builtin_tools: Sequence[str] = (), deny: Sequence[str] = (),
                 mcp_config: Sequence[str] = (), timeout: float = 120.0, connect_timeout: float = 30.0,
                 clear_after_turns: int | None = None, clear_after_bytes: int | None = None,
                 claude: Sequence[str] = ("claude",), env: Mapping[str, str] | None = None, show_hidden: bool = False):
        # Resolve against the caller's folder now: the child runs in another cwd.
        self.config_dir = Path(config_dir).expanduser().resolve() if config_dir else None
        self.cwd = Path(cwd).expanduser().resolve() if cwd else None
        self.chrome = chrome
        self.builtin_tools = tuple(builtin_tools)
        self.deny = tuple(deny)
        self.show_hidden = show_hidden
        self.mcp_config = tuple(absolute_config_arg(p) for p in mcp_config)
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        # Stateful browser workers (`--chrome`) keep MCP tab groups tied to one Claude Code session;
        # `/clear` resets that session and orphans open tabs, so auto-clear defaults to off (0) for chrome.
        self.clear_after_turns = (0 if chrome else CLEAR_AFTER_TURNS) if clear_after_turns is None else clear_after_turns
        self.clear_after_bytes = (0 if chrome else CLEAR_AFTER_BYTES) if clear_after_bytes is None else clear_after_bytes
        self.claude = tuple(claude)
        self._base_env = env
        self.state = WorkerState.NEW
        self.sentinel = f"claude-mcp-call:{secrets.token_hex(12)}"
        self.turns = 0
        self.calls_made = 0
        self.clears = 0
        self.resets = 0
        self.turns_since_clear = 0
        self.bytes_since_clear = 0
        self.boot_seconds = 0.0
        self.last_clear_seconds = 0.0
        self.served_by_anthropic: bool | None = None  # False only after Claude Code said so explicitly
        self.inits_seen = 0
        self.results_seen = 0
        self.total_cost_usd = 0.0  # the largest cumulative cost Claude Code reported; must stay 0
        self.claude_code_version = ""
        self.slash_commands: tuple[str, ...] = ()
        self._violation: str | None = None
        self._servers: dict[str, ServerInfo] = {}
        self._connectors_pending = False
        self._readers: list[threading.Thread] = []
        self._discovery_stale = True  # server set or tool offer changed since the last mcp_status
        self._status_tools_version = -1
        self._cleared_since_turn = False
        self.last_marker = ""
        # Wire names under overlapping server prefixes: the offer last seen with the candidates' tool lists, and the
        # wire names whose offer changed while those lists did not (their owner cannot be confirmed).
        self._offers: dict[str, tuple[str, tuple[object, ...]]] = {}
        self._unconfirmed: set[str] = set()
        self._lock = threading.RLock()  # one turn at a time
        self._ctl_lock = threading.Lock()  # control request ids; usable while a turn is in flight
        self._write_lock = threading.Lock()  # one writer on Claude Code's stdin
        self._cv = threading.Condition()
        self._inbox: deque[JSON] = deque()
        self._controls: dict[str, JSON] = {}
        self._control_counter = 0
        self._call_counter = 0
        self._stderr: deque[str] = deque(maxlen=200)
        self._proc: subprocess.Popen[str] | None = None
        self._server: FakeModelServer | None = None
        self._tmp: Path | None = None
        self._own_cwd: Path | None = None
        self._projects = ((self.config_dir or Path.home() / ".claude").resolve()) / "projects"
        self._outputs: Path | None = None
        self._preexisting: frozenset[str] = frozenset()
        self.conversation = Conversation(self.sentinel, allowed=self._is_own_artifact,
                                         webfetch_echo="WebFetch" in self.builtin_tools,
                                         builtins=frozenset((*RESOURCE_TOOLS, *self.builtin_tools)))
        self.conversation.confirm = self._confirm

    # -- lifecycle --

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def start(self) -> Self:
        if self.state is not WorkerState.NEW:
            raise WorkerError(f"worker already {self.state}")
        self.state = WorkerState.BOOTING
        started = time.monotonic()
        try:
            self._tmp = Path(tempfile.mkdtemp(prefix="claude-mcp-call-")).resolve()
            self._server = FakeModelServer(self.conversation)
            settings_path = self._tmp / "settings.json"
            profile, servers = unhidden_profile(self.config_dir) if self.show_hidden else (None, {})
            mcp_config = self.mcp_config
            if servers:
                extra = self._tmp / "mcp.json"
                with os.fdopen(os.open(extra, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                    json.dump({"mcpServers": servers}, file)
                mcp_config = (str(extra), *mcp_config)
            fd = os.open(settings_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            base = os.environ if self._base_env is None else self._base_env
            with os.fdopen(fd, "w") as file:
                json.dump(build_settings(self._server.url, self.deny, webfetch="WebFetch" in self.builtin_tools,
                                         no_proxy=loopback_no_proxy(base), profile=profile), file)
            command = build_command(settings_path, claude=self.claude, chrome=self.chrome,
                                    builtin_tools=self.builtin_tools, project=self.cwd is not None, mcp_config=mcp_config,
                                    user_settings=not self.show_hidden)
            if self.cwd is None:
                # A private folder per worker gives it its own ~/.claude/projects/<slug>: no other process spills there.
                self._own_cwd = private_dir(neutral_cwd(base) / secrets.token_hex(8))
            workdir = (self.cwd or self._own_cwd or Path.cwd()).resolve()
            if self._own_cwd is not None:
                # Only a private cwd proves that spill folders under its slug are this worker's. With a shared
                # project cwd other sessions spill there too, so spill notices are kept as they are.
                self._outputs = self._projects / project_slug(workdir)
                with suppress(OSError):
                    self._preexisting = frozenset(p.name for p in self._outputs.iterdir())
            # A new session makes every process the worker starts (Claude Code, its MCP servers, their helpers)
            # one process group that close() can end as a whole.
            try:
                self._proc = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                    cwd=workdir, env=child_env(self._server.url, self.config_dir, self._base_env), start_new_session=True,
                )
            except OSError as exc:
                raise WorkerError(f"could not run Claude Code ({self.claude[0]}): {exc}") from exc
            self._readers = [threading.Thread(target=self._read_stdout, name="cmcp-stdout", daemon=True),
                             threading.Thread(target=self._read_stderr, name="cmcp-stderr", daemon=True)]
            for reader in self._readers:
                reader.start()
            self._turn("warm")
            self._settle(None)
            self._clear()
            if self.served_by_anthropic is not False:
                raise ModelWasCalled("Claude Code never reported served_by_anthropic=false")
            self.state = WorkerState.READY
            self.boot_seconds = time.monotonic() - started
            return self
        except BaseException:
            self.state = WorkerState.BROKEN
            self.close()
            raise

    def close(self) -> None:
        if self.state is WorkerState.CLOSED:
            return
        proc = self._proc
        try:
            if proc is not None:
                with suppress(OSError):
                    if proc.stdin is not None:
                        proc.stdin.close()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    signal_group(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        signal_group(proc.pid, signal.SIGKILL)
                        proc.wait()
        finally:
            if proc is not None:
                self._end_group(proc.pid)
            self._proc = None
            if self._server is not None:
                self._server.close()
                self._server = None
            if self._tmp is not None:
                shutil.rmtree(self._tmp, ignore_errors=True)
                self._tmp = None
            if self._own_cwd is not None:
                # Only empty folders go: Claude Code deletes its spill folders on exit; anything left stays.
                for folder in (self._own_cwd, self._outputs):
                    with suppress(OSError):
                        if folder is not None:
                            folder.rmdir()
                self._own_cwd = None
            self.state = WorkerState.CLOSED
            with self._cv:
                self._cv.notify_all()

    def _end_group(self, pgid: int) -> None:
        """End every leftover process of the worker's group (helpers that inherited the pipes) and join the
        readers, which return once the last writer of each pipe is gone."""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not any(r.is_alive() for r in self._readers):
                break
            signal_group(pgid, sig)
            for reader in self._readers:
                reader.join(timeout=2)
        signal_group(pgid, signal.SIGKILL)

    def readers_alive(self) -> bool:
        return any(r.is_alive() for r in self._readers)

    def alive(self) -> bool:
        """True while the worker is READY and its Claude Code process still runs (it can die while idle)."""
        proc = self._proc
        return self.state is WorkerState.READY and proc is not None and proc.poll() is None

    def _is_own_artifact(self, path: Path) -> bool:
        """True for files in this worker's temp folder, or in a conversation folder that Claude Code created under
        this worker's `~/.claude/projects/<slug>` after the worker started. Claude Code names that folder with an
        id it never reports, so ownership comes from the slug (unique per worker without `cwd`) and creation time."""
        if self._tmp is not None and path.is_relative_to(self._tmp):
            return True
        outputs = self._outputs
        if outputs is None or not path.is_relative_to(outputs):
            return False
        parts = path.relative_to(outputs).parts
        return len(parts) >= 2 and parts[0] not in self._preexisting

    # -- stream-json I/O --

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                self._on_event(event)
        with self._cv:
            self._cv.notify_all()

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            self._stderr.append(line)

    def _violate(self, reason: str) -> None:
        if self._violation is None:
            self._violation = reason

    def _on_event(self, event: JSON) -> None:
        kind = event.get("type")
        with self._cv:
            if kind == "system" and event.get("subtype") == "init":
                self.inits_seen += 1
                servers = event.get("mcp_servers")
                if isinstance(servers, list):
                    merged = merge_observation(self._servers, (_server_info(x) for x in servers if isinstance(x, dict)))
                    if set(merged) != set(self._servers):
                        self._discovery_stale = True
                    self._servers = merged
                commands = event.get("slash_commands")
                if isinstance(commands, list):
                    self.slash_commands = tuple(str(c) for c in commands)
                served = event.get("served_by_anthropic")
                if served is False:
                    if self.served_by_anthropic is None:
                        self.served_by_anthropic = False
                else:
                    if served is True:
                        self.served_by_anthropic = True
                    self._violate(f"system:init reported served_by_anthropic={served!r} (must be false)")
                self.claude_code_version = str(event.get("claude_code_version") or self.claude_code_version)
            elif kind == "result":
                self.results_seen += 1
                cost = event.get("total_cost_usd")
                if isinstance(cost, bool) or not isinstance(cost, int | float):
                    self._violate(f"result without a numeric total_cost_usd ({cost!r})")
                else:
                    self.total_cost_usd = max(self.total_cost_usd, float(cost))
                    if cost != 0:
                        self._violate(f"Claude Code reported total_cost_usd={cost}")
                self._inbox.append(event)
            elif kind == "control_response":
                response = event.get("response")
                if isinstance(response, dict):
                    self._controls[str(response.get("request_id", ""))] = response
            elif kind == "conversation_reset":
                self.resets += 1
            self._cv.notify_all()

    def _check_evidence(self) -> None:
        with self._cv:
            violation = self._violation
        if violation is not None:
            self.state = WorkerState.BROKEN
            raise ModelWasCalled(violation)

    def _write(self, message: JSON) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise WorkerError("worker is not running")
        try:
            with self._write_lock:
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.state = WorkerState.BROKEN
            raise WorkerError(f"claude stdin closed: {self._stderr_tail()}") from exc

    def _stderr_tail(self) -> str:
        return "".join(self._stderr)[-800:].strip()

    def _wait(self, predicate: Callable[[], bool], what: str, timeout: float) -> None:
        """Wait for `predicate`. Recorded evidence of a model call wins over everything else: it is checked on every
        wakeup and before an exit or timeout error, so a process that reported a real model and then died or hung is
        ModelWasCalled (never retried), not a WorkerError."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                if self._violation is not None:
                    self.state = WorkerState.BROKEN
                    raise ModelWasCalled(self._violation)
                if predicate():
                    return
                proc = self._proc
                if proc is None or proc.poll() is not None:
                    # The exit can beat the stdout reader: let it drain what the process wrote (bounded), then judge
                    # the evidence again before calling this an ordinary failure.
                    self._drain_stdout(EXIT_DRAIN_SECONDS)
                    if self._violation is not None:
                        self.state = WorkerState.BROKEN
                        raise ModelWasCalled(self._violation)
                    if predicate():
                        return
                    self.state = WorkerState.BROKEN
                    code = None if proc is None else proc.returncode
                    raise WorkerError(f"claude exited during {what} (code {code}): {self._stderr_tail()}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._cv.wait(TIMEOUT_GRACE_SECONDS)  # a line already read may still be on its way to _on_event
                    if self._violation is not None:
                        self.state = WorkerState.BROKEN
                        raise ModelWasCalled(self._violation)
                    self.state = WorkerState.BROKEN
                    raise WorkerError(f"claude did not finish {what} within {timeout:.0f} s")
                self._cv.wait(min(remaining, 0.25))

    def _drain_stdout(self, seconds: float) -> None:
        """With `_cv` held: wait (releasing it) until the stdout reader has handled everything the exited process
        wrote, at most `seconds` (a helper that inherited the pipe can keep it open)."""
        until = time.monotonic() + seconds
        reader = next((r for r in self._readers if r.name == "cmcp-stdout"), None)
        while reader is not None and reader.is_alive() and self._violation is None:
            left = until - time.monotonic()
            if left <= 0:
                return
            self._cv.wait(min(left, 0.05))

    def _send_user(self, content: str, what: str, timeout: float | None = None) -> JSON:
        """Send one user message and return its `result` event, consumed from the inbox."""
        with self._cv:
            self._inbox.clear()
        self._write({"type": "user", "message": {"role": "user", "content": content}})
        self._wait(lambda: bool(self._inbox), what, timeout or self.timeout)
        with self._cv:
            return self._inbox.popleft()

    def _fresh_init(self, before: int, what: str) -> None:
        with self._cv:
            fresh = self.inits_seen - before
        if fresh < 1:
            raise ModelWasCalled(f"{what} finished without a fresh system:init saying served_by_anthropic=false")

    def _turn(self, label: str, marker: str | None = None) -> JSON:
        """One model turn, tagged with a unique marker. It must bring a fresh explicit-false `system:init`, a local
        model request whose current user message carries the marker, and a successful $0 result; else BROKEN."""
        marker = marker or new_marker()
        content = f"{self.sentinel} {label} {marker}"
        with self._cv:
            inits = self.inits_seen
        try:
            result = self._send_user(content, "a turn")
            self.turns += 1
            self.turns_since_clear += 1
            self.bytes_since_clear += len(content.encode())
            self._check_evidence()
            self._fresh_init(inits, "a turn")
            if result.get("is_error") or result.get("subtype") != "success":
                raise WorkerError(f"turn failed: {json.dumps(result, default=str)[:500]}")
            if not self.conversation.saw(marker):
                raise ModelWasCalled("a turn finished without a local model request for this turn (missing or stale)")
            if self._cleared_since_turn:
                carried = (self.conversation.markers_for(marker) or frozenset()) - {marker}
                if carried:
                    raise WorkerError(f"/clear did not reset the conversation: the next request still carried {len(carried)} "
                                      "earlier turn(s)")
                self._cleared_since_turn = False
            self.last_marker = marker
        except BaseException:
            self.state = WorkerState.BROKEN
            raise
        return result

    def control(self, subtype: str, timeout: float = 15.0, **fields: object) -> JSON:
        """Send one stream-json control request (for example `mcp_status`) and return its response."""
        with self._ctl_lock:
            self._control_counter += 1
            request_id = f"cmcp-ctl-{self._control_counter}"
        self._write({"type": "control_request", "request_id": request_id, "request": {"subtype": subtype, **fields}})
        self._wait(lambda: request_id in self._controls, f"control {subtype}", timeout)
        with self._cv:
            response = self._controls.pop(request_id)
        if response.get("subtype") != "success":
            raise WorkerError(f"control {subtype} failed: {json.dumps(response, default=str)[:500]}")
        inner = response.get("response")
        return inner if isinstance(inner, dict) else {}

    def mcp_status(self) -> list[ServerInfo]:
        """Live MCP status from Claude Code (`connected`, `needs-auth`, `failed`, `pending`), with readOnly annotations."""
        status = self.control("mcp_status")
        servers = status.get("mcpServers")
        infos = [_server_info(s) for s in servers if isinstance(s, dict)] if isinstance(servers, list) else []
        version = self.conversation.snapshot_version()
        _, _, raw = self.conversation.snapshot()
        with self._cv:
            if isinstance(servers, list):
                self._servers = merge_observation(self._servers, infos)
                self._discovery_stale = False
                self._status_tools_version = version
                self._note_offers(raw, self._servers)
            self._connectors_pending = bool(status.get("connectorsPending"))
            return [self._servers[i.name] for i in infos]

    @staticmethod
    def _candidates(wire: str, infos: Mapping[str, ServerInfo]) -> list[str]:
        return sorted(n for n in infos if wire.startswith(wire_prefix(n)))

    @staticmethod
    def _signature(candidates: Sequence[str], infos: Mapping[str, ServerInfo]) -> tuple[object, ...]:
        return tuple((n, infos[n].tools_known, tuple(sorted(infos[n].tool_names))) for n in candidates)

    def _note_offers(self, raw: Mapping[str, JSON], infos: Mapping[str, ServerInfo]) -> None:
        """Remember, for every wire name under overlapping prefixes, the offer that goes with the current tool lists.
        A changed list makes the new offer the confirmed one again."""
        for wire, tool in raw.items():
            candidates = self._candidates(wire, infos)
            if len(candidates) < 2:
                continue
            signature = self._signature(candidates, infos)
            seen = self._offers.get(wire)
            if seen is None or seen[1] != signature:
                self._offers[wire] = (offer_key(tool), signature)
                self._unconfirmed.discard(wire)

    def _offer_confirmed(self, wire: str, raw: Mapping[str, JSON], infos: Mapping[str, ServerInfo]) -> bool:
        """False when `wire` sits under overlapping prefixes and its offered definition changed while every candidate
        server's tool list stayed the same: Claude Code's lists lag the offer, so nobody can say who owns it."""
        candidates = self._candidates(wire, infos)
        if len(candidates) < 2:
            return True
        with self._cv:
            seen = self._offers.get(wire)
            if seen is not None and seen[1] == self._signature(candidates, infos) and seen[0] != offer_key(raw.get(wire)):
                self._unconfirmed.add(wire)
            return wire not in self._unconfirmed

    def _refresh_discovery(self) -> None:
        """Re-read `mcp_status` (tool lists, owners) when the server set or the tool offer changed since the last
        read, so schemas and ownership never describe an older offer."""
        with self._cv:
            stale = self._discovery_stale or self._status_tools_version != self.conversation.snapshot_version()
        if stale and self._proc is not None and self.state in (WorkerState.READY, WorkerState.BOOTING):
            self.mcp_status()

    def _infos(self) -> dict[str, ServerInfo]:
        with self._cv:
            return dict(self._servers)

    def _settle(self, names: Iterable[str] | None) -> None:
        """Run cheap local turns until the named servers (all when None) stop `pending` and claude.ai connectors
        are listed, or until `connect_timeout`. Claude Code connects servers lazily after the first turn. Then
        refresh the tool schemas once if a server connected after the last model request."""
        wanted = None if names is None else set(names)
        deadline = time.monotonic() + self.connect_timeout
        while True:
            infos = {s.name: s for s in self.mcp_status()}
            infos |= {n: s for n, s in self._infos().items() if n not in infos}
            relevant = infos.values() if wanted is None else [infos[n] for n in wanted if n in infos]
            waiting = any(s.status == "pending" for s in relevant) or (
                self._connectors_pending and (wanted is None or bool(wanted - set(infos))))
            if not waiting or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
            self._turn("warm")
            self._maybe_clear()
        if self._stale_servers():
            self._turn("refresh")
            self._maybe_clear()

    def _stale_servers(self) -> list[str]:
        """Connected servers with no tool in the last `tools[]`: they connected after that request."""
        _, names, _ = self.conversation.snapshot()
        return [n for n, s in self._infos().items()
                if s.status == "connected" and not any(t.startswith(wire_prefix(n)) for t in names)]

    def _clear(self) -> None:
        state = self.state
        self.state = WorkerState.CLEARING
        started = time.monotonic()
        with self._cv:
            resets = self.resets
            inits = self.inits_seen
        try:
            result = self._send_user("/clear", "/clear")
            self._wait(lambda: self.resets > resets, "/clear reset", self.timeout)
            self._check_evidence()
            if result.get("is_error") or result.get("subtype") != "success":
                raise WorkerError(f"/clear failed: {json.dumps(result, default=str)[:500]}")
            self._fresh_init(inits, "/clear")
        except BaseException:
            self.state = WorkerState.BROKEN
            raise
        self.clears += 1
        self._cleared_since_turn = True
        self.turns_since_clear = 0
        self.bytes_since_clear = 0
        self.last_clear_seconds = time.monotonic() - started
        self.state = state

    def _maybe_clear(self) -> None:
        if ((self.clear_after_turns > 0 and self.turns_since_clear >= self.clear_after_turns)
                or (self.clear_after_bytes > 0 and self.bytes_since_clear > self.clear_after_bytes)):
            self._clear()

    def clear(self) -> float:
        """Reset the conversation in place with `/clear` (MCP servers stay connected). Return the seconds it took."""
        with self._lock:
            self._require_ready()
            self._clear()
            return self.last_clear_seconds

    def ping(self) -> float:
        """Run one empty local turn (no tool call). Return the seconds it took."""
        with self._lock:
            self._require_ready()
            started = time.monotonic()
            self._turn("ping")
            elapsed = time.monotonic() - started
            self._maybe_clear()
            return elapsed

    def settle(self, names: Iterable[str]) -> list[ServerInfo]:
        """Give still-connecting servers another bounded chance: one cheap local turn (Claude Code connects servers
        after turns) when any of `names` is pending, then the usual settling up to `connect_timeout`."""
        wanted = set(names)
        with self._lock:
            self._require_ready()
            if any(self._infos().get(n, ServerInfo(n, "pending")).status == "pending" for n in wanted):
                self._turn("warm")
                self._maybe_clear()
            self._settle(wanted)
        return self.servers()

    def _require_ready(self) -> None:
        if self.state is not WorkerState.READY:
            raise WorkerError(f"worker is {self.state}; start a new Worker")

    # -- discovery --

    def servers(self) -> list[ServerInfo]:
        """Every MCP server of this profile with its last known status."""
        merged = self._infos()
        return [merged[name] for name in sorted(merged)]

    @staticmethod
    def _owners(wire: str, infos: Mapping[str, ServerInfo]) -> list[str]:
        """Servers that can own `wire`. Prefixes can overlap (`echo` and `echo__extra` both match
        `mcp__echo__extra__hi`); a server's known tool list (from `mcp_status`) rules it out when it lacks the tool."""
        owners = [n for n in infos if wire.startswith(wire_prefix(n))]
        if len(owners) > 1:
            # A server whose reported tool list (even an empty one) lacks the tool is not an owner; an unknown list
            # keeps the server in the running, which makes the wire name ambiguous.
            owners = [n for n in owners
                      if not infos[n].tools_known or wire.removeprefix(wire_prefix(n)) in
                      {sanitize_name(t) for t in infos[n].tool_names} | set(infos[n].tool_names)]
        return owners

    def _owner(self, wire: str, infos: Mapping[str, ServerInfo]) -> str | None:
        """The one server that owns `wire`; None when none or several (ambiguous) do."""
        owners = self._owners(wire, infos)
        return owners[0] if len(owners) == 1 else None

    def tool_specs(self, server: str | None = None) -> list[ToolSpec]:
        """Full input schemas of the tools Claude Code offered in the last turn (MCP tools and enabled built-ins)."""
        with self._lock:
            self._refresh_discovery()
        _, _, raw_tools = self.conversation.snapshot()
        infos = self._infos()
        specs: list[ToolSpec] = []
        for wire, raw in sorted(raw_tools.items()):
            if wire.startswith("mcp__"):
                owner = self._owner(wire, infos)
                if owner is None or not self._offer_confirmed(wire, raw_tools, infos):
                    continue
                name = wire.removeprefix(wire_prefix(owner))
            elif wire in self.conversation.builtins:
                owner, name = "", wire
            else:
                continue
            if server is not None and owner != server:
                continue
            schema = raw.get("input_schema")
            read_only = None
            if owner and infos[owner].tools_known:
                read_only = name in infos[owner].read_only_tools
            specs.append(ToolSpec(owner, name, wire, str(raw.get("description") or ""),
                                  schema if isinstance(schema, dict) else {}, read_only))
        return specs

    def schema(self, server: str, tool: str) -> ToolSpec | None:
        return next((s for s in self.tool_specs(server) if s.name in (tool, sanitize_name(tool))), None)

    # -- calls --

    def _resolve(self, call: Call, infos: Mapping[str, ServerInfo], names: frozenset[str]) -> tuple[str | None, str]:
        """(reason, wire): why `call` must not be dispatched, or the exact wire name to dispatch. Checks the exact
        server identity, the owner of the wire name (the same rule as `tool_specs`) and the enabled built-ins."""
        unavailable = unavailable_reason(call, infos, names, self.config_dir, self.builtin_tools)
        if not call.server:
            wire = resolve_wire_name(call, names, self.conversation.builtins)
            return (unavailable, "") if wire is None else (None, wire)
        info = infos.get(call.server)
        twins = [n for n in infos if n != call.server and sanitize_name(n) == sanitize_name(call.server)]
        wire = resolve_wire_name(call, names)
        if info is None or twins or info.status != "connected" or wire is None:
            return unavailable, ""
        _, _, raw = self.conversation.snapshot()
        if not self._offer_confirmed(wire, raw, infos):
            return (f"the owner of {wire!r} cannot be confirmed: its offer changed but Claude Code's tool lists for "
                    f"{', '.join(map(repr, self._candidates(wire, infos)))} did not; nothing was run"), ""
        owners = self._owners(wire, infos)
        if owners != [call.server]:
            others = ", ".join(repr(n) for n in owners if n != call.server)
            if call.server in owners:
                return (f"tool name {wire!r} is ambiguous between {call.server!r} and {others}; "
                        "deny one of the servers to call it"), ""
            return f"{wire!r} belongs to {others}, not to {call.server!r} (no tool {call.tool!r} there)", ""
        return None, wire

    def call_each(self, calls: Sequence[Call]) -> list[Answer | ToolFailed]:
        """Run `calls` in parallel in one turn. A failed call gives a ToolFailed in its place."""
        if not calls:
            return []
        with self._lock:
            self._require_ready()
            payloads = [json.dumps(dict(c.input)) for c in calls]  # a non-JSON input fails here, before any turn
            unsettled = {c.server for c in calls if c.server and self._infos().get(c.server, ServerInfo("", "pending")).status == "pending"}
            if unsettled:
                self._settle(unsettled)
            answers: list[Answer | ToolFailed | None] = [None] * len(calls)
            planned = self._plan(list(enumerate(zip(calls, payloads, strict=True))), answers)
            if planned:
                retry = self._dispatch(planned, answers)
                if retry:
                    # The offer changed under the plan: nothing ran. Re-read discovery and plan those calls once more.
                    self._discovery_stale = True
                    again = self._plan([(i, (calls[i], payloads[i])) for i in retry], answers)
                    if again:
                        self._dispatch(again, answers)
            self._maybe_clear()
            return [a for a in answers if a is not None]

    def _plan(self, items: Sequence[tuple[int, tuple[Call, str]]],
              answers: list[Answer | ToolFailed | None]) -> list[tuple[int, _Planned]]:
        """Resolve each call against fresh discovery and record the offer it was planned against."""
        self._refresh_discovery()
        infos = self._infos()
        _, names, raw = self.conversation.snapshot()
        with self._cv:
            inits = self.inits_seen
        planned: list[tuple[int, _Planned]] = []
        for index, (c, payload) in items:
            reason, wire = self._resolve(c, infos, names)
            if reason is not None:
                answers[index] = ToolFailed(c, reason)
                continue
            self._call_counter += 1
            planned.append((index, _Planned(f"toolu_cmcp_{self._call_counter}", c, payload, wire, offer_key(raw.get(wire)),
                                            names, frozenset(infos), inits)))
        return planned

    def _confirm(self, plan: Sequence[_Planned], names: frozenset[str], raw: Mapping[str, JSON]) -> dict[str, str]:
        """Called by the fake server with the request that would dispatch `plan`: refuse every call whose offer or
        owner differs from planning, or cannot be confirmed because this turn's `system:init` has not arrived."""
        deadline = time.monotonic() + 2.0
        with self._cv:
            while any(self.inits_seen <= p.inits for p in plan) and time.monotonic() < deadline:
                self._cv.wait(0.05)
            inits = self.inits_seen
            infos = dict(self._servers)
        status_failed = ""
        if any(p.call.server and len([n for n in infos if p.wire.startswith(wire_prefix(n))]) > 1 for p in plan):
            # Overlapping prefixes: only the tool lists at this moment can say who owns the wire name.
            try:
                self.mcp_status()
                infos = self._infos()
            except WorkerError as exc:
                status_failed = str(exc)
        refusals: dict[str, str] = {}
        for p in plan:
            if status_failed:
                reason = f"the owner of {p.wire!r} could not be confirmed ({status_failed}); nothing was run"
            elif inits <= p.inits:
                reason = "no system:init for this turn arrived before dispatch, so the tool's owner cannot be confirmed"
            elif names != p.names or offer_key(raw.get(p.wire)) != p.offer:
                reason = f"the tools on offer changed after planning ({p.wire!r}); nothing was run"
            elif frozenset(infos) != p.servers:
                reason = "the set of MCP servers changed after planning; nothing was run"
            elif p.call.server and not self._offer_confirmed(p.wire, raw, infos):
                reason = (f"the owner of {p.wire!r} cannot be confirmed: its offer changed but the tool lists did not; "
                          "nothing was run")
            elif p.call.server and self._owners(p.wire, infos) != [p.call.server]:
                reason = f"{p.wire!r} can no longer be confirmed as a tool of {p.call.server!r}; nothing was run"
            else:
                continue
            refusals[p.call_id] = reason
        if refusals:
            with self._cv:
                self._discovery_stale = True
        return refusals

    def _dispatch(self, planned: Sequence[tuple[int, _Planned]], answers: list[Answer | ToolFailed | None]) -> list[int]:
        """Run one turn for `planned`; fill `answers`. Return the indexes refused because the offer changed."""
        marker = new_marker()
        self.conversation.plan(marker, [p for _, p in planned])
        self.state = WorkerState.IN_FLIGHT
        try:
            self._turn("call", marker)
        finally:
            outcomes = self.conversation.take(p.call_id for _, p in planned)
        missing = [p.call for _, p in planned if outcomes[p.call_id] is None]
        if missing:
            self.state = WorkerState.BROKEN
            raise WorkerError(f"Claude Code returned no tool_result for {len(missing)} dispatched call(s): "
                              f"{', '.join(f'{c.server}/{c.tool}' for c in missing)}")
        self.state = WorkerState.READY
        _, names, _ = self.conversation.snapshot()
        infos = self._infos()
        refused: list[int] = []
        for index, p in planned:
            outcome = outcomes[p.call_id]
            if isinstance(outcome, OfferChanged):
                refused.append(index)
            if isinstance(outcome, Call):
                answers[index] = ToolFailed(p.call, unavailable_reason(p.call, infos, names, self.config_dir, self.builtin_tools))
            elif outcome is not None:
                answers[index] = outcome
            self.calls_made += 1
            self.bytes_since_clear += len(p.payload.encode())
            answer = answers[index]
            if answer is not None:
                self.bytes_since_clear += answer_bytes(answer)
        return refused

    def call_many(self, calls: Sequence[Call]) -> list[Answer]:
        """Run `calls` in parallel in one turn. Raises the first ToolFailed."""
        out: list[Answer] = []
        for answer in self.call_each(calls):
            if isinstance(answer, ToolFailed):
                raise answer
            out.append(answer)
        return out

    def call(self, server: str, tool: str, input: ToolInput | None = None) -> Answer:
        return self.call_many([Call(server, tool, input or {})])[0]

    def builtin(self, tool: str, input: ToolInput | None = None) -> Answer:
        """Call a Claude Code built-in tool (it must be in `builtin_tools`, except the MCP resource tools)."""
        return self.call("", tool, input)

    def list_resources(self, server: str | None = None) -> Answer:
        return self.builtin("ListMcpResourcesTool", {"server": server} if server else {})

    def read_resource(self, server: str, uri: str) -> Answer:
        return self.builtin("ReadMcpResourceTool", {"server": server, "uri": uri})

    def stats(self) -> dict[str, object]:
        convo = self.conversation
        return {
            "state": str(self.state), "turns": self.turns, "calls": self.calls_made, "clears": self.clears,
            "boot_seconds": round(self.boot_seconds, 3), "last_clear_seconds": round(self.last_clear_seconds, 3),
            "main_requests": convo.main_requests, "side_requests": convo.side_requests,
            "webfetch_echoes": convo.webfetch_echoes, "message_counts": list(convo.message_counts)[-5:],
            "served_by_anthropic": self.served_by_anthropic, "results_seen": self.results_seen,
            "total_cost_usd": self.total_cost_usd, "claude_code_version": self.claude_code_version,
        }
