"""A stand-in for `claude -p` that speaks the stream-json protocol against ANTHROPIC_BASE_URL (loopback only).

MCP servers it pretends to have:
- `echo` (connected): echo, image, lossless, big, fail, empty
- `locked` (needs-auth)
- `slow` (pending for FAKE_PENDING_TURNS turns, then connected with tool `hi`)
- `claude.ai Echo` (claudeai connector, connected): echo
"""

import base64
import contextlib
import json
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

PENDING_TURNS = int(os.environ.get("FAKE_PENDING_TURNS", "0"))
EXIT_AFTER = int(os.environ.get("FAKE_EXIT_AFTER_TURNS", "0"))
TMP = Path(tempfile.gettempdir())
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}}}


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def post(body: dict) -> bytes:
    url = os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages?beta=true"
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def parse_sse(raw: bytes) -> tuple[list[dict], str, dict]:
    blocks: dict[int, dict] = {}
    partial: dict[int, str] = {}
    stop = ""
    usage: dict = {}
    for chunk in raw.decode().split("\n\n"):
        data = next((line[6:] for line in chunk.splitlines() if line.startswith("data: ")), None)
        if data is None:
            continue
        event = json.loads(data)
        kind = event["type"]
        if kind == "message_start":
            usage = dict(event["message"]["usage"])
        elif kind == "content_block_start":
            blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta":
                blocks[event["index"]]["text"] += delta["text"]
            else:
                partial[event["index"]] = partial.get(event["index"], "") + delta["partial_json"]
        elif kind == "message_delta":
            stop = event["delta"]["stop_reason"]
    for index, text in partial.items():
        blocks[index]["input"] = json.loads(text)
    return [blocks[i] for i in sorted(blocks)], stop, usage


class Fake:
    def __init__(self, argv: list[str]):
        self.tools = argv[argv.index("--tools") + 1].split(",") if "--tools" in argv else []
        self.turn = 0
        self.history: list[dict] = []
        self.cost = 0.0

    def statuses(self) -> list[dict]:
        slow = "pending" if self.turn <= PENDING_TURNS else "connected"
        return [
            {"name": "echo", "status": "connected", "source": "user", "transport": "stdio",
             "tools": [{"name": "echo", "annotations": {"readOnly": True}}, {"name": "fail"}]},
            {"name": "locked", "status": "needs-auth", "source": "user"},
            {"name": "slow", "status": slow, "source": "plugin"},
            {"name": "claude.ai Echo", "status": "connected", "source": "claudeai"},
        ]

    def tool_defs(self) -> list[dict]:
        names = list(self.tools)
        names += [f"mcp__echo__{t}" for t in ("echo", "image", "lossless", "big", "fail", "empty")]
        names += ["mcp__claude_ai_Echo__echo"]
        if self.turn > PENDING_TURNS:
            names.append("mcp__slow__hi")
        return [{"name": n, "description": f"tool {n}", "input_schema": SCHEMA} for n in names]

    def init(self) -> None:
        emit({"type": "system", "subtype": "init", "tools": [t["name"] for t in self.tool_defs()],
              "mcp_servers": [{k: s[k] for k in ("name", "status", "source")} for s in self.statuses()],
              "served_by_anthropic": False, "claude_code_version": "0.0-fake", "slash_commands": ["clear"]})

    def run_tool(self, name: str, tool_input: dict) -> dict:
        if name == "WebFetch":
            body = {"model": "haiku", "stream": True, "messages": [{"role": "user", "content": (
                "\nWeb page content:\n---\n# Fake Page\n\nhello\n---\n\n" + tool_input.get("prompt", "") +
                "\n\nProvide a concise response based only on the content above. In your response:\n - rules\n")}]}
            blocks, _, _ = parse_sse(post(body))
            return {"content": blocks[0]["text"]}
        if name == "ListMcpResourcesTool":
            return {"content": json.dumps([{"uri": "file:///a", "server": tool_input.get("server", "echo")}])}
        if name == "ReadMcpResourceTool":
            return {"content": json.dumps({"contents": [{"uri": tool_input["uri"], "text": "resource body"}]})}
        short = name.rsplit("__", 1)[-1]
        if short in {"echo", "hi"}:
            return {"content": [{"type": "text", "text": json.dumps(tool_input, sort_keys=True)}]}
        if short == "image":
            data = base64.b64encode(b"LOSSY").decode()
            return {"content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}]}
        if short == "lossless":
            path = TMP / f"fake-claude-{os.getpid()}.png"
            path.write_bytes(b"ORIGINAL")
            data = base64.b64encode(b"LOSSY").decode()
            return {"content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
                                {"type": "text", "text": f"[Image: source: {path}]"}]}
        if short == "big":
            path = TMP / f"fake-claude-{os.getpid()}-big.txt"
            path.write_text("x" * 60_000)
            note = f"Output too large (60KB). Full output saved to: {path}\n\nPreview:\nxxx"
            return {"content": f"<persisted-output>\n{note}\n</persisted-output>"}
        if short == "fail":
            return {"content": "boom", "is_error": True}
        if short == "empty":
            return {"content": f"({name} completed with no output)"}
        return {"content": f"<tool_use_error>No such tool available: {name}</tool_use_error>", "is_error": True}

    def query(self, text: str) -> None:
        self.turn += 1
        self.init()
        self.history.append({"role": "user", "content": [{"type": "text", "text": text}]})
        while True:
            body = {"model": "haiku", "stream": True, "tools": self.tool_defs(),
                    "messages": [*self.history, {"role": "system", "content": "<total_tokens>1</total_tokens>"}]}
            blocks, stop, usage = parse_sse(post(body))
            self.cost += (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)) * 1e-6
            self.history.append({"role": "assistant", "content": blocks})
            emit({"type": "assistant", "message": {"role": "assistant", "content": blocks}})
            if stop != "tool_use":
                break
            results = []
            for block in blocks:
                if block["type"] == "tool_use":
                    results.append({"type": "tool_result", "tool_use_id": block["id"], **self.run_tool(block["name"], block["input"])})
            self.history.append({"role": "user", "content": results})
        emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "total_cost_usd": self.cost})
        if EXIT_AFTER and self.turn >= EXIT_AFTER:
            sys.exit(3)

    def handle(self, message: dict) -> None:
        if message.get("type") == "control_request":
            request = message["request"]
            if request["subtype"] == "mcp_status":
                response = {"mcpServers": self.statuses(), "connectorsPending": False}
                emit({"type": "control_response", "response": {"subtype": "success", "request_id": message["request_id"],
                                                               "response": response}})
            else:
                emit({"type": "control_response", "response": {"subtype": "error", "request_id": message["request_id"],
                                                               "error": "unknown"}})
            return
        content = message["message"]["content"]
        text = content if isinstance(content, str) else "".join(b.get("text", "") for b in content)
        if text.strip() == "/clear":
            self.history = []
            emit({"type": "conversation_reset", "trigger": "clear"})
            self.init()
            emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 0, "total_cost_usd": self.cost,
                  "local_command": "clear"})
            return
        self.query(text)


def main() -> None:
    argv = sys.argv[1:]
    if "--input-format" not in argv:
        # One-shot prompt mode (the trap check): send one model request and stop.
        with contextlib.suppress(OSError):
            post({"model": "haiku", "messages": [{"role": "user", "content": argv[argv.index("-p") + 1]}]})
        return
    fake = Fake(argv)
    for line in sys.stdin:
        if line.strip():
            fake.handle(json.loads(line))


if __name__ == "__main__":
    main()
