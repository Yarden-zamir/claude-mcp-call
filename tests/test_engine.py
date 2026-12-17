import base64
import json
import tempfile
import urllib.request
from pathlib import Path

import pytest

from claude_mcp_call.engine import (
    Answer,
    Call,
    Conversation,
    FakeModelServer,
    ServerInfo,
    ToolFailed,
    _Planned,
    build_command,
    build_settings,
    child_env,
    login_command,
    parse_tool_result,
    resolve_wire_name,
    sanitize_name,
    text_sse,
    tool_use_sse,
    unavailable_reason,
    unwrap_persisted,
    webfetch_markdown,
)

SENTINEL = "claude-mcp-call:test"
ROOTS = (Path(tempfile.gettempdir()).resolve(),)


def sse_events(raw: bytes) -> list[dict]:
    return [json.loads(line[6:]) for chunk in raw.decode().split("\n\n") for line in chunk.splitlines() if line.startswith("data: ")]


# --- launch contract ---


def test_child_env_scrubs_nested_session_and_isolates_profile() -> None:
    parent = {
        "PATH": "/bin", "HOME": "/h", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "9",
        "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_MESSAGING_TOKEN": "secret", "CLAUDE_PID": "1", "CLAUDE_AGENT_SDK_VERSION": "1",
        "CLAUDE_CONFIG_DIR": "/parent/profile", "ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_CUSTOM_HEADERS": "x",
        "ANTHROPIC_MODEL": "opus", "ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CODE_USE_BEDROCK": "1",
        "NO_PROXY": "corp.example",
    }
    env = child_env("http://127.0.0.1:5", None, parent)
    for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_PID", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CONFIG_DIR",
                "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_MODEL"):
        assert key not in env, key
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:5"
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "0"
    assert env["ANTHROPIC_API_KEY"] == "k" and env["CLAUDE_CODE_OAUTH_TOKEN"] == "t"
    assert env["NO_PROXY"] == env["no_proxy"] == "corp.example,127.0.0.1,localhost"
    assert env["PATH"] == "/bin"
    assert child_env("http://127.0.0.1:5", "/p/work", parent)["CLAUDE_CONFIG_DIR"] == "/p/work"


def test_build_command_launch_contract() -> None:
    cmd = build_command("/tmp/s.json")
    assert cmd[:2] == ["claude", "-p"]
    joined = " ".join(cmd)
    for part in ("--input-format stream-json", "--output-format stream-json", "--verbose", "--model haiku",
                 "--tools ListMcpResourcesTool,ReadMcpResourceTool", "--system-prompt x", "--setting-sources user ",
                 "--no-chrome", "--no-session-persistence", "--dangerously-skip-permissions", "--settings /tmp/s.json"):
        assert part in joined + " ", part
    cmd = build_command("/s", chrome=True, builtin_tools=["WebFetch", "ListMcpResourcesTool"], project=True, mcp_config=["a.json"])
    assert "--chrome" in cmd and "--no-chrome" not in cmd
    assert cmd[cmd.index("--tools") + 1] == "ListMcpResourcesTool,ReadMcpResourceTool,WebFetch"
    assert cmd[cmd.index("--setting-sources") + 1] == "user,project,local"
    assert cmd[-2:] == ["--mcp-config", "a.json"]


def test_build_settings_uses_denied_never_allowed() -> None:
    settings = build_settings("http://127.0.0.1:1", ["claude.ai Slack", "claude.ai Slack"], webfetch=True)
    assert settings["deniedMcpServers"] == [{"serverName": "claude.ai Slack"}]
    assert "allowedMcpServers" not in settings
    assert settings["disableAllHooks"] is True
    assert settings["skipWebFetchPreflight"] is True
    env = settings["env"]
    assert isinstance(env, dict) and env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1"


def test_wire_names_and_login_command() -> None:
    assert sanitize_name("claude.ai Microsoft 365") == "claude_ai_Microsoft_365"
    tools = {"mcp__plugin_slack_slack__slack_read", "mcp__a__my_tool", "WebFetch"}
    assert resolve_wire_name(Call("plugin:slack:slack", "slack_read", {}), tools) == "mcp__plugin_slack_slack__slack_read"
    assert resolve_wire_name(Call("a", "my.tool", {}), tools) == "mcp__a__my_tool"
    assert resolve_wire_name(Call("", "WebFetch", {}), tools) == "WebFetch"
    assert resolve_wire_name(Call("", "Bash", {}), tools) is None
    assert login_command("atuin") == "claude mcp login atuin"
    assert login_command("claude.ai Microsoft 365", "/p/w") == 'CLAUDE_CONFIG_DIR="/p/w" claude mcp login "claude.ai Microsoft 365"'


def test_unavailable_reasons_are_actionable() -> None:
    servers = {
        "auth": ServerInfo("auth", "needs-auth"), "bad": ServerInfo("bad", "failed", error="HTTP 502"),
        "wait": ServerInfo("wait", "pending"), "ok": ServerInfo("ok", "connected"),
    }
    names = ["mcp__ok__read"]
    assert "claude mcp login auth" in unavailable_reason(Call("auth", "t", {}), servers, names)
    assert "HTTP 502" in unavailable_reason(Call("bad", "t", {}), servers, names)
    assert "still connecting" in unavailable_reason(Call("wait", "t", {}), servers, names)
    assert "no tool 'x' (tools: read)" in unavailable_reason(Call("ok", "x", {}), servers, names)
    assert "not configured" in unavailable_reason(Call("ghost", "x", {}), servers, names)
    assert "builtin_tools=['Bash']" in unavailable_reason(Call("", "Bash", {}), servers, names)


# --- fake model wire format and conversation state machine ---


def test_tool_use_sse_shape() -> None:
    events = sse_events(tool_use_sse("m1", [("c1", "mcp__a__t", '{"x": 1}'), ("c2", "WebFetch", "{}")]))
    assert events[0]["type"] == "message_start" and events[0]["message"]["usage"] == {"input_tokens": 0, "output_tokens": 0}
    starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
    assert [(b["id"], b["name"]) for b in starts] == [("c1", "mcp__a__t"), ("c2", "WebFetch")]
    assert events[-2]["delta"]["stop_reason"] == "tool_use"
    text = sse_events(text_sse("m2", "hi"))
    assert text[2]["delta"]["text"] == "hi" and text[-2]["delta"]["stop_reason"] == "end_turn"


def main_body(*messages: dict, tools: list[str] | None = None) -> bytes:
    body = {"stream": True, "messages": list(messages), "tools": [{"name": n, "input_schema": {}} for n in (tools or [])]}
    return json.dumps(body).encode()


def test_conversation_turn_state_machine() -> None:
    convo = Conversation(SENTINEL, ROOTS)
    call = Call("a", "t", {"q": 1})
    convo.plan("[turn 1]", [_Planned("toolu_1", call, '{"q": 1}'), _Planned("toolu_2", Call("a", "missing", {}), "{}")])
    user = {"role": "user", "content": [{"type": "text", "text": f"{SENTINEL} [turn 1]"}]}
    system = {"role": "system", "content": "<total_tokens>1</total_tokens>"}
    code, kind, raw = convo.handle("/v1/messages?beta=true", main_body(user, system, tools=["mcp__a__t"]))
    assert (code, kind) == (200, "text/event-stream")
    starts = [e["content_block"] for e in sse_events(raw) if e["type"] == "content_block_start"]
    assert [b["id"] for b in starts] == ["toolu_1"]
    assert convo.unresolved == {"toolu_2": Call("a", "missing", {})}
    result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "A"}]}]}
    assistant = {"role": "assistant", "content": starts}
    code, _, raw = convo.handle("/v1/messages", main_body(user, assistant, result, system, tools=["mcp__a__t"]))
    assert sse_events(raw)[-2]["delta"]["stop_reason"] == "end_turn"
    out = convo.take(["toolu_1", "toolu_2", "toolu_3"])
    assert out["toolu_1"] == "A" and isinstance(out["toolu_1"], Answer)
    assert out["toolu_2"] == Call("a", "missing", {})
    assert out["toolu_3"] is None
    assert convo.main_requests == 2 and convo.message_counts == [2, 4]
    assert convo.tool_names == {"mcp__a__t"}


def test_conversation_side_requests_and_routes() -> None:
    convo = Conversation(SENTINEL, ROOTS, webfetch_echo=True)
    page = "\nWeb page content:\n---\n# Title\n\nbody\n---\n\nraw\n\nProvide a concise response based only on the content above. x\n"
    body = json.dumps({"stream": False, "messages": [{"role": "user", "content": page}]}).encode()
    code, kind, raw = convo.handle("/v1/messages", body)
    assert (code, kind) == (200, "application/json")
    assert json.loads(raw)["content"][0]["text"] == "# Title\n\nbody"
    assert convo.webfetch_echoes == 1 and convo.side_requests == 1 and convo.main_requests == 0
    other = json.dumps({"stream": True, "messages": [{"role": "user", "content": "title this"}]}).encode()
    assert sse_events(convo.handle("/v1/messages", other)[2])[2]["delta"]["text"] == "ok"
    assert convo.handle("/v1/messages/count_tokens", b"{}")[2] == b'{"input_tokens":0}'
    assert convo.handle("/v1/complete", b"{}")[0] == 404
    assert convo.handle("/v1/messages", b"not json")[0] == 400


def test_webfetch_markdown_variants() -> None:
    text = "\nWeb page content:\n---\nA\n---\n\nB\n---\n\nmy prompt\n\nProvide a concise response based only on the content above."
    assert webfetch_markdown(text, "my prompt") == "A\n---\n\nB"
    assert webfetch_markdown(text) == "A\n---\n\nB"
    assert webfetch_markdown("no marker") is None


def test_fake_model_server_is_loopback_http() -> None:
    server = FakeModelServer(Conversation(SENTINEL, ROOTS))
    try:
        assert server.url.startswith("http://127.0.0.1:")
        req = urllib.request.Request(server.url + "/v1/messages", data=main_body({"role": "user", "content": "side"}))
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.headers["Content-Type"] == "text/event-stream"
            assert b"end_turn" in resp.read()
    finally:
        server.close()


# --- tool results ---


def test_persisted_output_unwrap(tmp_path: Path) -> None:
    saved = tmp_path / "out.txt"
    saved.write_text("x" * 60_000)
    wrapped = f"<persisted-output>\nOutput too large. Full output saved to: {saved}\n\nPreview\n</persisted-output>"
    blocks = unwrap_persisted(wrapped, (tmp_path.resolve(),))
    assert blocks == [{"type": "text", "text": "x" * 60_000}]
    assert unwrap_persisted(wrapped, (Path("/nonexistent-root"),)) is None
    saved.write_text(json.dumps([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]))
    assert unwrap_persisted(wrapped, (tmp_path.resolve(),)) == [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
    saved.write_text(json.dumps([{"id": 1}]))
    assert unwrap_persisted(wrapped, (tmp_path.resolve(),)) == [{"type": "text", "text": '[{"id": 1}]'}]
    answer = parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": wrapped}, (tmp_path.resolve(),))
    assert answer == '[{"id": 1}]'


def test_images_lossless_and_base64(tmp_path: Path) -> None:
    original = tmp_path / "shot.png"
    original.write_bytes(b"ORIGINAL")
    lossy = base64.b64encode(b"LOSSY").decode()
    block = {"content": [
        {"type": "text", "text": "see "},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": lossy}},
        {"type": "text", "text": f"[Image: source: {original}]"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": lossy}},
        {"type": "text", "text": "done"},
    ]}
    answer = parse_tool_result(Call("s", "t", {}), "mcp__s__t", block, (tmp_path.resolve(),))
    assert isinstance(answer, Answer)
    assert answer == "see done"
    assert [(i.media_type, i.data) for i in answer.images] == [("image/png", b"ORIGINAL"), ("image/webp", b"LOSSY")]


def test_tool_result_error_and_empty_placeholder() -> None:
    failed = parse_tool_result(Call("s", "t", {"a": 1}), "mcp__s__t", {"is_error": True, "content": "boom"}, ROOTS)
    assert isinstance(failed, ToolFailed) and failed.reason == "boom" and "s/t" in str(failed)
    empty = parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": "(mcp__s__t completed with no output)"}, ROOTS)
    assert empty == "" and isinstance(empty, Answer)


@pytest.mark.parametrize("bad", [None, 5, [{"type": "image", "source": {"type": "base64", "data": "!!"}}]])
def test_tool_result_tolerates_odd_content(bad: object) -> None:
    assert parse_tool_result(Call("s", "t", {}), "w", {"content": bad}, ROOTS) == ""


def test_neutral_cwd_is_stable_and_private(tmp_path: Path) -> None:
    from claude_mcp_call.engine import neutral_cwd

    first = neutral_cwd({"XDG_CACHE_HOME": str(tmp_path)})
    assert first == tmp_path / "claude-mcp-call" / "workdir" == neutral_cwd({"XDG_CACHE_HOME": str(tmp_path)})
    assert first.stat().st_mode & 0o077 == 0
