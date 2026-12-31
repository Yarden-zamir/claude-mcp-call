import base64
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from portable import has_mode, in_profile

from claude_mcp_call import system
from claude_mcp_call.engine import (
    Answer,
    BoundedHandler,
    Call,
    Conversation,
    FakeModelServer,
    LoopbackServer,
    ServerInfo,
    ToolFailed,
    _Planned,
    build_command,
    build_settings,
    child_env,
    inspect_command,
    login_command,
    neutral_cwd,
    parse_tool_result,
    private_dir,
    resolve_wire_name,
    sanitize_name,
    text_sse,
    tool_use_sse,
    unavailable_reason,
    unhidden_profile,
    unwrap_persisted,
    webfetch_markdown,
)

SENTINEL = "claude-mcp-call:test"


def sse_events(raw: bytes) -> list[dict]:
    return [json.loads(line[6:]) for chunk in raw.decode().split("\n\n") for line in chunk.splitlines() if line.startswith("data: ")]


# --- launch contract ---


def test_child_env_scrubs_nested_session_and_isolates_profile() -> None:
    parent = {
        "PATH": "/bin", "HOME": "/h", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SSE_PORT": "9",
        "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_MESSAGING_TOKEN": "secret", "CLAUDE_PID": "1", "CLAUDE_AGENT_SDK_VERSION": "1",
        "CLAUDE_CONFIG_DIR": "/parent/profile", "ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_CUSTOM_HEADERS": "x",
        "ANTHROPIC_MODEL": "opus", "ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CODE_USE_BEDROCK": "1",
        "NO_PROXY": "corp.example", "CMCP_MCP_TOKEN": "proxy-bearer",
    }
    env = child_env("http://127.0.0.1:5", None, parent)
    for key in ("CMCP_MCP_TOKEN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_SESSION_ID",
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


def test_a_worker_can_load_what_the_profile_hides(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text(json.dumps({
        "disableClaudeAiConnectors": True, "deniedMcpServers": [{"serverName": "docs"}], "enabledPlugins": {"chat@x": True},
        "env": {"CORP": "1", "ANTHROPIC_BASE_URL": "https://elsewhere"}}))
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"docs": {"command": "docs"}}}))
    profile, servers = unhidden_profile(tmp_path)
    assert servers == {"docs": {"command": "docs"}} and profile["enabledPlugins"] == {"chat@x": True}
    settings = build_settings("http://127.0.0.1:1", ["noise"], profile=profile)
    assert "disableClaudeAiConnectors" not in settings and settings["deniedMcpServers"] == [{"serverName": "noise"}]
    env = settings["env"]
    assert isinstance(env, dict) and env["CORP"] == "1" and env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1"
    for project, sources in ((False, "project"), (True, "project,local")):  # never `user`, whose settings hide servers
        command = build_command("/s", project=project, user_settings=False)
        assert command[command.index("--setting-sources") + 1] == sources
    assert unhidden_profile(tmp_path / "missing") == ({}, {})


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
    assert resolve_wire_name(Call("", "mcp__a__my_tool", {}), tools) is None
    assert resolve_wire_name(Call("", "WebFetch", {}), tools, builtins=["ListMcpResourcesTool"]) is None
    assert login_command("atuin") == "claude mcp login atuin"
    assert login_command("claude.ai Example Docs", Path("/p/my profile")) == (
        in_profile("/p/my profile", "claude mcp login 'claude.ai Example Docs'"))
    assert login_command("$(rm -rf ~)") == "claude mcp login '$(rm -rf ~)'"
    assert inspect_command("a'b", Path("/p")) == in_profile("/p", "claude mcp get " + ("'a''b'" if system.WINDOWS else "'a'\"'\"'b'"))


def test_unavailable_reasons_are_actionable() -> None:
    servers = {
        "auth": ServerInfo("auth", "needs-auth"), "bad": ServerInfo("bad", "failed", error="HTTP 502"),
        "wait": ServerInfo("wait", "pending"), "ok": ServerInfo("ok", "connected"),
    }
    names = ["mcp__ok__read"]
    assert "claude mcp login auth" in unavailable_reason(Call("auth", "t", {}), servers, names)
    failed = unavailable_reason(Call("bad", "t", {}), servers, names, Path("/p/work dir"))
    assert "HTTP 502" in failed and in_profile("/p/work dir", "claude mcp get bad") in failed
    assert "still connecting" in unavailable_reason(Call("wait", "t", {}), servers, names)
    assert "no tool 'x' (tools: read)" in unavailable_reason(Call("ok", "x", {}), servers, names)
    assert "not configured" in unavailable_reason(Call("ghost", "x", {}), servers, names)
    assert "builtin_tools=['Bash']" in unavailable_reason(Call("", "Bash", {}), servers, names)
    assert "MCP wire name" in unavailable_reason(Call("", "mcp__ok__read", {}), servers, names)
    twins = {"claude.ai Echo": ServerInfo("claude.ai Echo", "connected"), "claude_ai_Echo": ServerInfo("claude_ai_Echo", "connected")}
    assert "ambiguous" in unavailable_reason(Call("claude.ai Echo", "t", {}), twins, ["mcp__claude_ai_Echo__t"])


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
    convo = Conversation(SENTINEL)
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
    assert convo.main_requests == 2 and list(convo.message_counts) == [2, 4]
    assert convo.tool_names == {"mcp__a__t"}


def test_conversation_side_requests_and_routes() -> None:
    convo = Conversation(SENTINEL, webfetch_echo=True)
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
    server = FakeModelServer(Conversation(SENTINEL))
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
    def mine(path: Path) -> bool:
        return path.is_relative_to(tmp_path.resolve())

    saved = tmp_path / "out.txt"
    saved.write_text("x" * 60_000)
    wrapped = f"<persisted-output>\nOutput too large. Full output saved to: {saved}\n\nPreview\n</persisted-output>"
    blocks = unwrap_persisted(wrapped, mine)
    assert blocks == [{"type": "text", "text": "x" * 60_000}]
    assert unwrap_persisted(wrapped, lambda p: False) is None
    blocks_json = json.dumps([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])
    saved.write_text(blocks_json)
    assert unwrap_persisted(wrapped, mine) == [{"type": "text", "text": blocks_json}]  # raw output, never reinterpreted
    saved.write_text(json.dumps([{"id": 1}]))
    assert unwrap_persisted(wrapped, mine) == [{"type": "text", "text": '[{"id": 1}]'}]
    answer = parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": wrapped}, mine)
    assert answer == '[{"id": 1}]'


def test_images_lossless_and_base64(tmp_path: Path) -> None:
    def mine(path: Path) -> bool:
        return path.is_relative_to(tmp_path.resolve())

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
    answer = parse_tool_result(Call("s", "t", {}), "mcp__s__t", block, mine)
    assert isinstance(answer, Answer)
    assert answer == "see done"
    assert [(i.media_type, i.data) for i in answer.images] == [("image/png", b"ORIGINAL"), ("image/webp", b"LOSSY")]


def test_tool_result_error_and_empty_placeholder() -> None:
    failed = parse_tool_result(Call("s", "t", {"a": 1}), "mcp__s__t", {"is_error": True, "content": "boom"})
    assert isinstance(failed, ToolFailed) and failed.reason == "boom" and "s/t" in str(failed)
    empty = parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": "(mcp__s__t completed with no output)"})
    assert empty == "" and isinstance(empty, Answer)


@pytest.mark.parametrize("bad", [None, 5, [{"type": "image", "source": {"type": "base64", "data": "!!"}}]])
def test_tool_result_tolerates_odd_content(bad: object) -> None:
    assert parse_tool_result(Call("s", "t", {}), "w", {"content": bad}) == ""


def test_neutral_cwd_and_cache_are_private_even_when_they_exist(tmp_path: Path) -> None:
    cache = tmp_path / "claude-mcp-call"
    cache.mkdir(mode=0o755)
    cache.chmod(0o755)
    (cache / "workdir").mkdir(mode=0o755)
    (cache / "workdir").chmod(0o755)
    first = neutral_cwd({"XDG_CACHE_HOME": str(tmp_path)})
    assert first == cache / "workdir" == neutral_cwd({"XDG_CACHE_HOME": str(tmp_path)})
    assert has_mode(cache, 0o700) and has_mode(first, 0o700)
    fresh = private_dir(tmp_path / "new" / "dir")
    assert has_mode(fresh, 0o700)


def test_private_dir_refuses_a_symlink(tmp_path: Path) -> None:
    from claude_mcp_call import WorkerError

    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(WorkerError, match="real directory"):
        private_dir(tmp_path / "link")


def test_unverified_origin_keeps_original_text_and_inline_image(tmp_path: Path) -> None:
    saved = tmp_path / "out.txt"
    saved.write_text("SECRET FILE")
    wrapped = f"<persisted-output>\nOutput too large. Full output saved to: {saved}\n</persisted-output>"
    assert parse_tool_result(Call("s", "t", {}), "w", {"content": wrapped}) == wrapped
    other = tmp_path / "other.png"
    other.write_bytes(b"NOT OURS")
    lossy = base64.b64encode(b"LOSSY").decode()
    block = {"content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": lossy}},
                         {"type": "text", "text": f"[Image: source: {other}]"}]}
    answer = parse_tool_result(Call("s", "t", {}), "w", block)
    assert isinstance(answer, Answer) and [(i.media_type, i.data) for i in answer.images] == [("image/jpeg", b"LOSSY")]


def test_message_count_history_is_bounded() -> None:
    convo = Conversation(SENTINEL)
    user = {"role": "user", "content": f"{SENTINEL} x"}
    for _ in range(200):
        convo.handle("/v1/messages", main_body(user))
    assert len(convo.message_counts) == 64 and convo.main_requests == 200


def _handler_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if "process_request_thread" in t.name]


@pytest.mark.parametrize("partial", [b"", b"POST /v1/messages HTTP/1.1\r\nContent-Length: 100\r\n\r\nabc"])
def test_loopback_close_drops_idle_and_unfinished_connections(partial: bytes) -> None:
    server = FakeModelServer(Conversation(SENTINEL))
    loopback = server.server
    client = socket.create_connection(("127.0.0.1", loopback.server_port), timeout=5)
    try:
        if partial:
            client.sendall(partial)
        deadline = time.monotonic() + 5
        while loopback.open_connections() == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert loopback.open_connections() == 1 and _handler_threads()
        server.close()
        assert client.recv(1024) == b""  # EOF: the server closed the accepted socket
        deadline = time.monotonic() + 5
        while _handler_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _handler_threads()
        assert loopback.open_connections() == 0
    finally:
        client.close()


def test_loopback_rejects_bad_lengths() -> None:
    class Handler(BoundedHandler):
        def do_POST(self) -> None:
            body = self.read_body()
            if body is not None:
                self.send_bytes(200, "text/plain", body)

    server = LoopbackServer(Handler)
    try:
        for length, code in (("-5", 400), ("nope", 400), (str(70 * 1024 * 1024), 413)):
            req = urllib.request.Request(server.url + "/x", data=b"", headers={"Content-Length": length}, method="POST")
            with pytest.raises(urllib.error.HTTPError) as info:
                urllib.request.urlopen(req, timeout=5)
            assert info.value.code == code
    finally:
        server.close()


def test_settings_env_forces_both_proxy_bypass_spellings() -> None:
    from claude_mcp_call.engine import loopback_no_proxy

    settings = build_settings("http://127.0.0.1:1", no_proxy=loopback_no_proxy({"no_proxy": "corp"}))
    env = settings["env"]
    assert isinstance(env, dict)
    assert env["NO_PROXY"] == env["no_proxy"] == "corp,127.0.0.1,localhost"


def test_spill_path_formats() -> None:
    from claude_mcp_call.engine import spill_path

    builtin = "<persisted-output>\nOutput too large (195.3KB). Full output saved to: /a/b.txt\n\nPreview\n</persisted-output>"
    mcp = ("Error: result (200,000 characters across 1 line) exceeds maximum allowed tokens. Output has been saved to "
           "/p/-slug/conv/tool-results/mcp-echo-big-1-x.txt.\nFormat: Plain text\nSearch within the file.\n")
    assert spill_path(builtin) == "/a/b.txt"
    assert spill_path(mcp) == "/p/-slug/conv/tool-results/mcp-echo-big-1-x.txt"
    assert spill_path("Error: something else") is None
    assert spill_path("plain text") is None


def test_mcp_spill_is_unwrapped_only_when_owned(tmp_path: Path) -> None:
    saved = tmp_path / "mcp-echo-big.txt"
    saved.write_text("m" * 1000)
    notice = ("Error: result (1,000 characters across 1 line) exceeds maximum allowed tokens. "
              f"Output has been saved to {saved}.\nFormat: x\n")

    def mine(path: Path) -> bool:
        return path.is_relative_to(tmp_path.resolve())

    assert parse_tool_result(Call("s", "t", {}), "w", {"content": notice}, mine) == "m" * 1000
    assert parse_tool_result(Call("s", "t", {}), "w", {"content": notice}) == notice


def test_relative_mcp_config_becomes_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_mcp_call.engine import absolute_config_arg

    monkeypatch.chdir(tmp_path)
    assert absolute_config_arg("a.json") == str((tmp_path / "a.json").resolve())
    assert absolute_config_arg(' {"mcpServers": {}}') == ' {"mcpServers": {}}'



def test_mcp_plain_text_spill_round_trips_exactly(tmp_path: Path) -> None:
    def mine(path: Path) -> bool:
        return path.is_relative_to(tmp_path.resolve())

    # The tool's own output is JSON that happens to look like one text block (seen live: 200,030 characters).
    original = json.dumps([{"type": "text", "text": "q" * 200_000}])
    saved = tmp_path / "mcp-s-t.txt"
    saved.write_text(original)
    plain = (f"Error: result ({len(original):,} characters across 1 line) exceeds maximum allowed tokens. "
             f"Output has been saved to {saved}.\nFormat: Plain text\nSearch within the file.\n")
    answer = parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": plain}, mine)
    assert answer == original and len(answer) == len(original)
    encoded = plain.replace("Format: Plain text", "Format: JSON")
    assert parse_tool_result(Call("s", "t", {}), "mcp__s__t", {"content": encoded}, mine) == "q" * 200_000


def test_spill_encodes_blocks_only_for_declared_json() -> None:
    from claude_mcp_call.engine import spill_encodes_blocks

    notice = "Error: result (1 characters across 1 line) exceeds maximum allowed tokens. Output has been saved to /a.txt.\n"
    assert not spill_encodes_blocks(notice + "Format: Plain text\n")
    assert spill_encodes_blocks(notice + "Format: JSON\n")
    assert not spill_encodes_blocks("<persisted-output>\nFull output saved to: /a.txt\nFormat: JSON\n</persisted-output>")


def test_tool_metadata_replaced_only_when_reported() -> None:
    from claude_mcp_call.engine import _server_info, merge_observation

    first = merge_observation({}, [_server_info({"name": "s", "status": "connected", "transport": "stdio",
                                                 "tools": [{"name": "a", "annotations": {"readOnly": True}}]})])
    flipped = merge_observation(first, [_server_info({"name": "s", "status": "connected",
                                                      "tools": [{"name": "a", "annotations": {"readOnly": False}}]})])
    assert flipped["s"].read_only_tools == frozenset() and flipped["s"].tool_names == {"a"}
    assert flipped["s"].transport == "stdio"
    emptied = merge_observation(first, [_server_info({"name": "s", "status": "connected", "tools": []})])
    assert emptied["s"].tools_known and emptied["s"].tool_names == frozenset() and emptied["s"].read_only_tools == frozenset()
    omitted = merge_observation(first, [_server_info({"name": "s", "status": "connected"})])
    assert omitted["s"].tools_known and omitted["s"].tool_names == {"a"} and omitted["s"].read_only_tools == {"a"}
    unknown = _server_info({"name": "t", "status": "connected"})
    assert not unknown.tools_known
