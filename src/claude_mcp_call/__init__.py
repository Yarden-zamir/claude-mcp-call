"""Call tools of MCP servers and claude.ai connectors through Claude Code, with no model call.

Two ways to call:

1. One-shot (`call`, `call_many`, `call_each`): runs each tool in an `mcp_tool` hook on UserPromptSubmit,
   with a guard hook that exits 2 so the model never runs and `ANTHROPIC_BASE_URL` pointed at a closed
   local port. Each session checks `num_turns == 0` and `total_cost_usd == 0`.
2. Dynamic multi-step (`Session`): starts one Claude Code process with `--tools ""` (no built-in tools),
   `--no-session-persistence`, `"disableAllHooks": true`, and `ANTHROPIC_BASE_URL` pointed at a local
   in-process fake `/v1/messages` server. Your Python script drives `tool_use` turns directly in one live
   session (~0.3-0.9 s per step), unwraps large `<persisted-output>` payloads, and receives binary images
   in `Answer.images`. No model request ever leaves `127.0.0.1`.
"""

import argparse
import base64
import http.server
import json
import mimetypes
import os
import queue
import secrets
import string
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol, Self, TypedDict
from urllib.parse import urlsplit

__all__ = [
    "SESSIONS",
    "Answer",
    "Call",
    "Image",
    "ModelWasCalled",
    "Server",
    "Session",
    "ToolFailed",
    "call",
    "call_each",
    "call_many",
    "session",
    "verify",
]

GUARD = "claude-mcp-call guard"
# Claude Code writes this to stderr when a tool answered and the answer blocked the prompt.
ANSWERED = "The MCP tool's answer is not a hook's JSON output"
NO_MODEL_API = "http://127.0.0.1:9"
MODEL_PATH = "/v1/messages"
COUNT_TOKENS_PATH = "/v1/messages/count_tokens"
FAKE_MODEL = "claude-haiku-4-5-20251001"
TOOL_NAME_CHARS = frozenset(string.ascii_letters + string.digits + "_-")
BLOCK_KEYS = frozenset({"type", "text", "source", "annotations", "cache_control"})
# Disable cloud providers that bypass ANTHROPIC_BASE_URL, plus non-essential background traffic.
ISOLATION_ENV: dict[str, str] = {
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ENABLE_TOOL_SEARCH": "false",
}

type ToolInput = Mapping[str, object]
type WireCall = tuple[str, str, str]  # (tool_use_id, mcp__server__tool, pre-serialized JSON input)
type SSEEvent = tuple[str, dict[str, object]]
type TurnPayload = tuple[set[str], dict[str, Answer | ToolFailed]]

# (num_turns, total_cost_usd) of each one-shot hook session in this process. Log it to show that no model ran.
SESSIONS: list[tuple[int, float]] = []


class _HookResponse(TypedDict, total=False):
    hook_id: str
    hook_event: str
    subtype: str
    exit_code: int
    stdout: str
    stderr: str


class _ImageSource(TypedDict, total=False):
    type: str
    media_type: str
    data: str


class _ContentBlock(TypedDict, total=False):
    type: str
    text: str
    source: _ImageSource


class _ToolResultBlock(TypedDict, total=False):
    type: str
    tool_use_id: str
    is_error: bool
    content: str | list[_ContentBlock]


class ToolCallable(Protocol):
    def __call__(self, **kwargs: object) -> Answer: ...


class Call(NamedTuple):
    server: str  # the name that `claude mcp list` shows, for example "claude.ai Microsoft 365"
    tool: str
    input: ToolInput


@dataclass(frozen=True, slots=True)
class Image:
    """An image returned by an MCP tool (prefers the original lossless file when Claude Code saved one)."""

    media_type: str
    data: bytes


class Answer(str):
    """Tool answer text (behaves as a normal `str`), with any returned images on `.images`."""

    images: tuple[Image, ...]

    def __new__(cls, text: str, images: tuple[Image, ...] = ()) -> Self:
        obj = super().__new__(cls, text)
        obj.images = images
        return obj


class ModelWasCalled(RuntimeError):
    pass


class ToolFailed(RuntimeError):
    """A tool call that failed. `reason` is the full text that Claude Code or the server gave."""

    def __init__(self, call: Call, reason: str):
        self.call = call
        self.reason = reason
        super().__init__(f"{call.server}/{call.tool} {json.dumps(dict(call.input))[:300]}: {reason[:500]}")


def _child_env(model_api: str, config_dir: str | None) -> dict[str, str]:
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [p.strip() for p in no_proxy.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in parts:
            parts.append(host)
    joined = ",".join(parts)
    env = os.environ | ISOLATION_ENV | {"ANTHROPIC_BASE_URL": model_api, "NO_PROXY": joined, "no_proxy": joined}
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


# --- One-shot hook sessions -------------------------------------------------------------------------


def settings_for(calls: Sequence[Call], timeout: int, deny: Sequence[str], model_api: str) -> dict[str, object]:
    guard: dict[str, object] = {"type": "command", "command": f"echo '{GUARD}' >&2; exit 2"}
    tools: list[dict[str, object]] = [
        {"type": "mcp_tool", "server": c.server, "tool": c.tool, "input": dict(c.input), "onFailure": "block", "timeout": timeout}
        for c in calls
    ]
    return {
        # The env of a settings file beats the process env, and --settings beats user settings.
        # Only managed (enterprise) settings rank higher: `--verify` shows when they win.
        "env": ISOLATION_ENV | {"ANTHROPIC_BASE_URL": model_api},
        "deniedMcpServers": [{"serverName": name} for name in deny],
        "hooks": {"UserPromptSubmit": [{"hooks": [guard, *tools]}]},
    }


def session(calls: Sequence[Call], timeout: int = 120, deny: Sequence[str] | None = None, model_api: str = NO_MODEL_API,
            config_dir: str | None = None) -> list[str | ToolFailed]:
    """One Claude Code session that runs `calls` in parallel. Return the answers in the order of `calls`.
    A call that failed gives a ToolFailed in its place. `config_dir` picks another Claude Code login (CLAUDE_CONFIG_DIR)."""
    with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
        json.dump(settings_for(calls, timeout, deny or (), model_api), file)
        file.flush()
        run = subprocess.run(
            ["claude", "-p", "x", "--model", "haiku", "--settings", file.name, "--output-format", "stream-json", "--verbose", "--include-hook-events"],
            check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout + 60,
            env=_child_env(model_api, config_dir),
        )
    started: list[str] = []
    responses: dict[str, _HookResponse] = {}
    result: dict[str, object] | None = None
    for line in run.stdout.splitlines():
        event = json.loads(line)
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            result = event
        if event.get("hook_event") != "UserPromptSubmit":
            continue
        if event.get("subtype") == "hook_started":
            started.append(str(event["hook_id"]))
        if event.get("subtype") == "hook_response":
            responses[str(event["hook_id"])] = event
    if result is None:
        raise RuntimeError(f"no result from claude: {run.stderr[-500:]}")
    raw_turns = result.get("num_turns")
    raw_cost = result.get("total_cost_usd")
    turns = int(raw_turns) if isinstance(raw_turns, int | float) else -1
    cost = float(raw_cost) if isinstance(raw_cost, int | float) else 0.0
    SESSIONS.append((turns, cost))
    if turns != 0 or cost:
        raise ModelWasCalled(f"num_turns={raw_turns} cost={raw_cost}")
    # Claude Code starts command hooks first, then mcp_tool hooks in the order of the settings.
    # Limit: hook_started events carry no input, so this order is the only link from answer to call.
    # Revisit when the events name the tool or its input.
    if len(started) != len(calls) + 1:
        raise RuntimeError(f"expected {len(calls) + 1} hooks, started {len(started)}")
    if GUARD not in responses[started[0]].get("stderr", ""):
        raise RuntimeError("the guard hook did not start first")
    answers: list[str | ToolFailed] = []
    for c, hook_id in zip(calls, started[1:], strict=True):
        response = responses[hook_id]
        if response.get("exit_code", 0) != 0 and not response.get("stderr", "").startswith(ANSWERED):
            answers.append(ToolFailed(c, response.get("stderr", "")))
        else:
            answers.append(response.get("stdout", ""))
    return answers


def call_many(calls: Sequence[Call], timeout: int = 120, deny: Sequence[str] | None = None, config_dir: str | None = None) -> list[str]:
    """Run all calls in one Claude Code session, in parallel. Return the answers in the order of `calls`.

    `deny` names MCP servers to turn off. Use it when a plugin and a claude.ai connector point at the same
    server: Claude Code then suppresses the plugin, and the hook finds it "not connected".
    `config_dir` picks another Claude Code login (CLAUDE_CONFIG_DIR), with its own connectors and MCP servers.
    """
    answers = call_each(calls, timeout, deny, config_dir)
    out: list[str] = []
    for answer in answers:
        if isinstance(answer, ToolFailed):
            raise answer
        out.append(answer)
    return out


def call_each(calls: Sequence[Call], timeout: int = 120, deny: Sequence[str] | None = None,
              config_dir: str | None = None) -> list[str | ToolFailed]:
    """Like call_many, but a call that fails gives a ToolFailed in its place and the other answers still come back.
    Use it when one server can be down, for example before its login is done."""
    return session(calls, timeout, deny, config_dir=config_dir) if calls else []


def call(server: str, tool: str, input: ToolInput | None = None, timeout: int = 120, deny: Sequence[str] | None = None,
         config_dir: str | None = None) -> str:
    return call_many([Call(server, tool, input or {})], timeout, deny, config_dir)[0]


# --- Dynamic single-session scripting (local fake /v1/messages) -------------------------------------


class _LocalServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False


def _sanitize_name(name: str) -> str:
    """Match Claude Code's MCP tool naming: non-[A-Za-z0-9_-] characters become `_`."""
    return "".join(ch if ch in TOOL_NAME_CHARS else "_" for ch in name)


def _resolve_wire_name(server: str, tool: str, available: set[str]) -> str | None:
    prefix = f"mcp__{_sanitize_name(server)}__"
    for candidate in (f"{prefix}{tool}", f"{prefix}{_sanitize_name(tool)}"):
        if candidate in available:
            return candidate
    return None


def _sse(events: Sequence[SSEEvent]) -> bytes:
    return "".join(f"event: {event}\ndata: {json.dumps(data)}\n\n" for event, data in events).encode()


def _message_start(msg_id: str) -> SSEEvent:
    # Report 1 token so Claude Code never triggers client-side context compaction across long scripts.
    return ("message_start", {"type": "message_start", "message": {
        "id": msg_id, "type": "message", "role": "assistant", "content": [],
        "model": FAKE_MODEL, "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }})


def _tool_use_sse(msg_id: str, calls: Sequence[WireCall]) -> bytes:
    events: list[SSEEvent] = [_message_start(msg_id)]
    for index, (call_id, tool_name, payload_json) in enumerate(calls):
        events += [
            ("content_block_start", {"type": "content_block_start", "index": index,
                                     "content_block": {"type": "tool_use", "id": call_id, "name": tool_name, "input": {}}}),
            ("content_block_delta", {"type": "content_block_delta", "index": index,
                                     "delta": {"type": "input_json_delta", "partial_json": payload_json}}),
            ("content_block_stop", {"type": "content_block_stop", "index": index}),
        ]
    events += [
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return _sse(events)


def _end_turn_sse(msg_id: str) -> bytes:
    return _sse([
        _message_start(msg_id),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}}),
        ("message_stop", {"type": "message_stop"}),
    ])


def _end_turn_json(msg_id: str) -> bytes:
    return json.dumps({
        "id": msg_id, "type": "message", "role": "assistant", "model": FAKE_MODEL,
        "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }).encode()


def _is_safe_path(path: Path, allowed_roots: Sequence[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def _is_content_blocks(parsed: object) -> bool:
    """True only when `parsed` is a non-empty list of Anthropic/MCP content blocks, not an arbitrary JSON array."""
    if not isinstance(parsed, list) or not parsed:
        return False
    for item in parsed:
        if not isinstance(item, dict) or not (set(item) <= BLOCK_KEYS):
            return False
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            continue
        if kind == "image" and isinstance(item.get("source"), dict):
            continue
        return False
    return True


def _unwrap_persisted(text: str, allowed_roots: Sequence[Path]) -> list[_ContentBlock] | None:
    """When Claude Code spills a large tool output to `<persisted-output>`, read the saved file now
    (before `--no-session-persistence` deletes it on exit), restricted to Claude's own temp/project folders."""
    if not text.startswith("<persisted-output>\n") or "Full output saved to: " not in text:
        return None
    raw_path = text.split("Full output saved to: ", 1)[1].partition("\n")[0].strip()
    if not raw_path:
        return None
    saved_path = Path(raw_path)
    if not _is_safe_path(saved_path, allowed_roots) or not saved_path.is_file():
        return None
    try:
        raw = saved_path.read_text()
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
        if _is_content_blocks(parsed):
            return parsed
    except ValueError:
        pass
    return [{"type": "text", "text": raw}]


def _image_from_block(block: _ContentBlock, next_block: _ContentBlock | None,
                      allowed_roots: Sequence[Path]) -> tuple[Image | None, bool]:
    """Extract an Image from an Anthropic image block. If the following block is `[Image: source: <path>]`
    and that file exists under Claude's folders, read the original lossless bytes from disk."""
    consumed_next = False
    if next_block and next_block.get("type") == "text":
        note_raw = next_block.get("text")
        note = note_raw.strip() if isinstance(note_raw, str) else ""
        if note.startswith("[Image: source: ") and note.endswith("]"):
            consumed_next = True
            path = Path(note.removeprefix("[Image: source: ").removesuffix("]").strip())
            if _is_safe_path(path, allowed_roots) and path.is_file():
                try:
                    source = block.get("source") or {}
                    media_type = mimetypes.guess_type(path.name)[0] or source.get("media_type") or "application/octet-stream"
                    return Image(media_type=media_type, data=path.read_bytes()), True
                except OSError:
                    pass
    source = block.get("source") or {}
    data = source.get("data")
    if source.get("type") == "base64" and isinstance(data, str):
        try:
            return Image(media_type=source.get("media_type") or "image/png", data=base64.b64decode(data)), consumed_next
        except ValueError:
            return None, consumed_next
    return None, consumed_next


def _parse_tool_result(c: Call, wire_name: str, block: _ToolResultBlock, allowed_roots: Sequence[Path]) -> Answer | ToolFailed:
    content = block.get("content")
    raw_blocks: list[_ContentBlock]
    if isinstance(content, str):
        raw_blocks = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        raw_blocks = [item for item in content if isinstance(item, dict)]
    else:
        raw_blocks = []

    blocks: list[_ContentBlock] = []
    for item in raw_blocks:
        item_text = item.get("text")
        if item.get("type") == "text" and isinstance(item_text, str):
            unwrapped = _unwrap_persisted(item_text, allowed_roots)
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
            nxt = blocks[i + 1] if i + 1 < len(blocks) else None
            image, consumed = _image_from_block(item, nxt, allowed_roots)
            if image is not None:
                images.append(image)
            i += 2 if consumed else 1
            continue
        item_text = item.get("text")
        if item.get("type") == "text" and isinstance(item_text, str):
            texts.append(item_text)
        i += 1
    text = "".join(texts)
    if block.get("is_error"):
        return ToolFailed(c, text)
    # When an MCP tool returns empty content, Claude Code substitutes "(<wire_name> completed with no output)".
    if not images and text == f"({wire_name} completed with no output)":
        text = ""
    return Answer(text, tuple(images))


def _is_main_conversation(body: dict[str, object], sentinel: str) -> bool:
    """Distinguish this Session's conversation from any side/helper `/v1/messages` request."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    first = messages[0]
    if not isinstance(first, dict):
        return False
    content = first.get("content")
    if isinstance(content, str):
        return sentinel in content
    if isinstance(content, list):
        return any(isinstance(b, dict) and isinstance(b.get("text"), str) and sentinel in b["text"] for b in content)
    return False


class Server:
    """Bound handle to one MCP server inside a `Session`, so scripts can call `m365.get_me()` or `m365.call(...)`."""

    def __init__(self, parent: Session, name: str):
        self._session = parent
        self.name = name

    def call(self, tool: str, /, **kwargs: object) -> Call:
        """Build a `Call` for `Session.call_many` or `Session.call_each`."""
        return Call(self.name, tool, kwargs)

    def tools(self) -> list[str]:
        """Tool names currently connected on this server."""
        prefix = f"mcp__{_sanitize_name(self.name)}__"
        return sorted(name.removeprefix(prefix) for name in self._session._tools if name.startswith(prefix))

    def __call__(self, tool: str, /, **kwargs: object) -> Answer:
        """Call a tool by string name (useful for tool names containing hyphens)."""
        return self._session.call(self.name, tool, kwargs)

    def __getattr__(self, tool: str) -> ToolCallable:
        if tool.startswith("_"):
            raise AttributeError(tool)

        def invoke(**kwargs: object) -> Answer:
            return self._session.call(self.name, tool, kwargs)

        invoke.__name__ = tool
        return invoke


class Session:
    """One live Claude Code process driven dynamically by Python over a local fake `/v1/messages` server.

    No real LLM ever runs: `ANTHROPIC_BASE_URL` points at `127.0.0.1`, `--tools ""` removes built-in tools,
    and `"disableAllHooks": true` stops user/project hooks from running.
    """

    def __init__(self, timeout: int = 120, deny: Sequence[str] | None = None, config_dir: str | None = None):
        self.timeout = timeout
        self.deny = list(deny or ())
        self.config_dir = config_dir
        self.turns = 0
        self.calls_made = 0
        self._tools: set[str] = set()
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._broken = False
        self._sentinel = f"claude-mcp-call:{secrets.token_hex(8)}"
        self._to_claude: queue.Queue[list[WireCall] | None] = queue.Queue()
        self._from_claude: queue.Queue[TurnPayload] = queue.Queue()
        self._pending_calls: dict[str, tuple[Call, str]] = {}
        self._server: _LocalServer | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stderr: deque[str] = deque(maxlen=200)
        self._stderr_thread: threading.Thread | None = None
        self._settings_path: Path | None = None
        self._turn_counter = 0
        config_root = Path(config_dir) if config_dir else Path.home() / ".claude"
        self._allowed_roots = tuple(p.resolve() for p in (config_root / "projects", Path(tempfile.gettempdir())))

    def __enter__(self) -> Self:
        outer = self

        class FakeAnthropic(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                route = urlsplit(self.path).path
                if route == COUNT_TOKENS_PATH:
                    self._send(200, "application/json", b'{"input_tokens":1}')
                    return
                if route != MODEL_PATH:
                    self._send(404, "text/plain", b"not found")
                    return
                body = json.loads(raw)
                if not isinstance(body, dict) or not _is_main_conversation(body, outer._sentinel):
                    # Side/helper requests from Claude Code get an immediate no-op reply without disturbing the loop.
                    if body.get("stream") if isinstance(body, dict) else False:
                        self._send(200, "text/event-stream", _end_turn_sse("side"))
                    else:
                        self._send(200, "application/json", _end_turn_json("side"))
                    return
                tool_names = {str(t["name"]) for t in body.get("tools", []) if isinstance(t, dict) and "name" in t}
                # Parse tool_results right here (while Claude is alive and any persisted/image files exist on disk).
                # Claude Code can append a trailing system message after the user tool_result message, so scan all messages.
                parsed: dict[str, Answer | ToolFailed] = {}
                pending = dict(outer._pending_calls)
                if pending:
                    for msg in body.get("messages") or ():
                        content = msg.get("content") if isinstance(msg, dict) else None
                        if not isinstance(content, list):
                            continue
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                tid = str(block.get("tool_use_id", ""))
                                if tid in pending:
                                    orig_call, wire_name = pending[tid]
                                    parsed[tid] = _parse_tool_result(orig_call, wire_name, block, outer._allowed_roots)
                outer._from_claude.put((tool_names, parsed))
                action: list[WireCall] | None = None
                while not outer._closing.is_set():
                    try:
                        action = outer._to_claude.get(timeout=0.1)
                        break
                    except queue.Empty:
                        continue
                outer._turn_counter += 1
                msg_id = f"m{outer._turn_counter}"
                payload = _end_turn_sse(msg_id) if action is None else _tool_use_sse(msg_id, action)
                self._send(200, "text/event-stream", payload)

            def _send(self, code: int, content_type: str, payload: bytes) -> None:
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self._server = _LocalServer(("127.0.0.1", 0), FakeAnthropic)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self._server.server_port}"

        settings_file = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self._settings_path = Path(settings_file.name)
        try:
            json.dump({
                "env": ISOLATION_ENV | {"ANTHROPIC_BASE_URL": url},
                "disableAllHooks": True,
                "deniedMcpServers": [{"serverName": name} for name in self.deny],
            }, settings_file)
            settings_file.close()

            self._proc = subprocess.Popen(
                ["claude", "-p", self._sentinel, "--model", "haiku", "--tools", "", "--no-session-persistence",
                 "--dangerously-skip-permissions", "--settings", str(self._settings_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                env=_child_env(url, self.config_dir),
            )
            self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
            self._stderr_thread.start()
            self._tools, _ = self._wait_claude()
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            self._stderr.append(line)

    def _wait_claude(self) -> TurnPayload:
        proc = self._proc
        if proc is None:
            raise RuntimeError("Session is not open")
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                return self._from_claude.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None:
                    self._broken = True
                    if self._stderr_thread is not None:
                        self._stderr_thread.join(timeout=1.0)
                    detail = "".join(self._stderr)[-500:].strip()
                    raise RuntimeError(f"claude exited early (code {proc.returncode}): {detail}") from None
        self._broken = True
        raise TimeoutError(f"claude did not answer within {self.timeout} s")

    def __exit__(self, *_: object) -> None:
        self._closing.set()
        self._to_claude.put(None)
        try:
            if self._proc is not None:
                try:
                    self._proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait()
        finally:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.kill()
                self._proc.wait()
            self._proc = None
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
                self._server = None
            if self._settings_path is not None:
                self._settings_path.unlink(missing_ok=True)
                self._settings_path = None

    def server(self, name: str) -> Server:
        """Return a bound handle to one MCP server (`m365 = mcp.server('claude.ai Microsoft 365')`)."""
        return Server(self, name)

    def __getitem__(self, name: str) -> Server:
        return self.server(name)

    def tools(self) -> list[str]:
        """All connected MCP tool names in this session."""
        return sorted(name for name in self._tools if name.startswith("mcp__"))

    def call_each(self, calls: Sequence[Call]) -> list[Answer | ToolFailed]:
        """Run `calls` in parallel in this live session. Failed calls return `ToolFailed` in place."""
        if not calls:
            return []
        with self._lock:
            if self._proc is None or self._broken:
                raise RuntimeError("Session is closed or broken (start a new `with Session(...) as mcp:`)")
            answers: list[Answer | ToolFailed | None] = [None] * len(calls)
            wire_calls: list[WireCall] = []
            id_to_index: dict[str, int] = {}
            pending: dict[str, tuple[Call, str]] = {}

            for index, c in enumerate(calls):
                wire_name = _resolve_wire_name(c.server, c.tool, self._tools)
                if wire_name is None:
                    prefix = f"mcp__{_sanitize_name(c.server)}__"
                    if not any(name.startswith(prefix) for name in self._tools):
                        answers[index] = ToolFailed(c, f"MCP server {c.server!r} is not connected")
                    else:
                        answers[index] = ToolFailed(c, f"MCP server {c.server!r} has no tool {c.tool!r}")
                    continue
                # Serialize eagerly on the caller thread so non-JSON inputs fail immediately instead of hanging.
                payload_json = json.dumps(dict(c.input))
                call_id = f"c{self.turns}_{index}"
                pending[call_id] = (c, wire_name)
                id_to_index[call_id] = index
                wire_calls.append((call_id, wire_name, payload_json))

            if not wire_calls:
                return [a for a in answers if a is not None]

            self._pending_calls = pending
            self.turns += 1
            self.calls_made += len(wire_calls)
            try:
                self._to_claude.put(wire_calls)
                self._tools, parsed = self._wait_claude()
            finally:
                self._pending_calls = {}
            for call_id, index in id_to_index.items():
                if call_id not in parsed:
                    self._broken = True
                    raise RuntimeError(f"missing tool_result for {call_id} ({calls[index]})")
                answers[index] = parsed[call_id]
            return [a for a in answers if a is not None]

    def call_many(self, calls: Sequence[Call]) -> list[Answer]:
        """Run `calls` in parallel in this live session. Raises `ToolFailed` on the first failed call."""
        answers = self.call_each(calls)
        out: list[Answer] = []
        for answer in answers:
            if isinstance(answer, ToolFailed):
                raise answer
            out.append(answer)
        return out

    def call(self, server: str, tool: str, input: ToolInput | None = None) -> Answer:
        """Run one tool call in this live session."""
        return self.call_many([Call(server, tool, input or {})])[0]


# --- Verify and CLI ---------------------------------------------------------------------------------


def verify(probe: Call | None = None, deny: Sequence[str] | None = None) -> None:
    """Prove that no real model runs with this Claude Code version. A local trap server takes the model API:
    1. A normal prompt must send a model request to the trap. Otherwise Claude Code ignores ANTHROPIC_BASE_URL.
    2. A one-shot hook session must send none. With `probe`, that tool must also answer.
    3. A `Session` must run cleanly against its own local server. With `probe`, that tool must also answer."""
    hits: list[str] = []

    class Trap(http.server.BaseHTTPRequestHandler):
        def refuse(self) -> None:
            hits.append(f"{self.command} {self.path}")
            self.send_response(503)
            self.end_headers()

        do_GET = do_POST = do_HEAD = refuse

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = _LocalServer(("127.0.0.1", 0), Trap)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        control = json.dumps({"env": ISOLATION_ENV | {"ANTHROPIC_BASE_URL": url}})
        prompt = subprocess.Popen(["claude", "-p", "say hi", "--settings", control], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_child_env(url, None))
        try:
            deadline = time.time() + 60
            while not any(MODEL_PATH in h for h in hits) and prompt.poll() is None and time.time() < deadline:
                time.sleep(0.2)
        finally:
            prompt.kill()
            prompt.wait()
        if not any(MODEL_PATH in h for h in hits):
            raise RuntimeError(f"a normal prompt sent no model request to the trap: Claude Code ignores ANTHROPIC_BASE_URL. Requests: {hits}")
        print(f"1. ok: a normal prompt sent its model request to the trap ({hits[-1]})")
        hits.clear()
        answers = session([probe] if probe else [], deny=deny, model_api=url)
        model = [h for h in hits if MODEL_PATH in h]
        if model:
            raise RuntimeError(f"a blocked session sent model requests: {model}")
        print(f"2. ok: a blocked hook session sent no model request. Other requests: {hits or 'none'}")
        if probe:
            if isinstance(answers[0], ToolFailed):
                raise answers[0]
            print(f"   {probe.server}/{probe.tool} answered {len(answers[0])} characters")
        with Session(deny=deny) as mcp:
            print(f"3. ok: Session connected {len(mcp.tools())} MCP tool(s) over local fake API")
            if probe:
                ans = mcp.call(probe.server, probe.tool, probe.input)
                print(f"   {probe.server}/{probe.tool} answered {len(ans)} characters, {len(ans.images)} image(s)")
    finally:
        server.shutdown()
        server.server_close()


def main() -> None:
    description = (__doc__ or "").split("\n\n")[0]
    parser = argparse.ArgumentParser(prog="claude-mcp-call", description=description)
    parser.add_argument("server", nargs="?", help='MCP server name, as `claude mcp list` shows it')
    parser.add_argument("tool", nargs="?", help="tool name")
    parser.add_argument("input", nargs="?", default="{}", help="tool input as JSON (default: {})")
    parser.add_argument("--deny", action="append", default=[], metavar="SERVER", help="turn off this MCP server (repeat for more)")
    parser.add_argument("--timeout", type=int, default=120, help="seconds per tool (default: 120)")
    parser.add_argument("--verify", action="store_true", help="prove that no model call can happen; with a server and tool, call it too")
    args = parser.parse_args()
    if bool(args.server) != bool(args.tool):
        parser.error("give both a server and a tool")
    probe = Call(args.server, args.tool, json.loads(args.input)) if args.server else None
    if args.verify:
        verify(probe, args.deny)
        return
    if probe is None:
        parser.error("give a server and a tool, or --verify")
    print(call(probe.server, probe.tool, probe.input, args.timeout, args.deny))
    turns, cost = SESSIONS[-1]
    print(f"num_turns {turns}, total_cost_usd {cost}", file=sys.stderr)
