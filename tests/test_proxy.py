import base64
import http.client
import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from claude_mcp_call import Answer, Call, Image, OfferChanged, ReadOnlyPolicy, ServerInfo, ToolFailed, ToolSpec
from claude_mcp_call.config import Profile
from claude_mcp_call.proxy import PROTOCOL_VERSIONS, HttpProxy, Proxy, parse_bind, serve_stdio
from claude_mcp_call.registry import RegistryError, ServerEntry

SCHEMA = {"type": "object", "properties": {"channel": {"type": "string"}}, "required": ["channel"]}
TOOLS = {
    "chat": ["read_channel", "send_message", "search", "add_reaction", "mystery", "snapshot"],
    "docs": ["get_page", "update_page", "search"],
}
NAMES = {"chat": "plugin:chat:chat", "docs": "claude.ai Docs"}


class StubBackend:
    """A Client stand-in: two servers, a built-in, resources and an image tool."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.offer_changes = 0

    def servers(self) -> list[ServerEntry]:
        profile = Profile("default", Path("/tmp/p"), "default")
        out = [ServerEntry(profile, ServerInfo(NAMES[k], "connected"), k) for k in TOOLS]
        out.append(ServerEntry(profile, ServerInfo("broken", "needs-auth"), "broken"))
        return out

    def tools(self, server: str) -> list[ToolSpec]:
        if server == "":
            return [ToolSpec("", n, n, f"built-in {n}", {"type": "object"}) for n in ("WebFetch", "ListMcpResourcesTool")]
        if server not in TOOLS:
            raise RegistryError(f"unknown server {server!r}")
        return [ToolSpec(NAMES[server], t, f"mcp__{server}__{t}", f"{t} of {server}", SCHEMA, t == "read_channel")
                for t in TOOLS[server]]

    def call(self, server: str, tool: str, input: Mapping[str, object] | None = None, *,
             coalesce_ttl: float | None = None) -> Answer:
        args = dict(input or {})
        self.calls.append((server, tool, args))
        if tool == "ListMcpResourcesTool":
            if args["server"] == "chat":
                return Answer(json.dumps([{"uri": "chat://a", "name": "A", "mimeType": "text/plain", "server": "chat"},
                                          {"uri": "shared://x", "name": "X", "server": "chat"}]))
            return Answer(json.dumps([{"uri": "docs://b", "server": "docs"}, {"uri": "shared://x", "server": "docs"}]))
        if tool == "ReadMcpResourceTool":
            if args["uri"] == "missing://":
                raise ToolFailed(Call("", tool, args), "resource not found")
            if args["uri"] == "docs://b":
                return Answer(json.dumps({"contents": [{"uri": "docs://b", "mimeType": "application/octet-stream", "blob": "AAE="}]}))
            return Answer(json.dumps({"contents": [{"uri": args["uri"], "mimeType": "text/plain", "text": f"body of {args['server']}"}]}))
        if tool == "snapshot":
            return Answer("", (Image("image/png", b"\x89PNG"),))
        if tool == "mystery":
            raise ToolFailed(Call(server, tool, args), "boom")
        if tool == "search" and self.offer_changes:
            self.offer_changes -= 1
            raise OfferChanged(Call(server, tool, args), "offer changed")
        return Answer(json.dumps({"server": server, "tool": tool, "input": args}))


def rpc(proxy: Proxy, method: str, params: dict[str, object] | None = None, rid: int = 1) -> Any:
    response = proxy.handle({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})})
    assert response is not None
    return response


def handle(proxy: Proxy, payload: object) -> Any:
    return proxy.handle_payload(payload)


def names(proxy: Proxy) -> list[str]:
    return [t["name"] for t in rpc(proxy, "tools/list")["result"]["tools"]]


def test_initialize_ping_and_errors() -> None:
    proxy = Proxy(StubBackend(), only=["chat"])
    result = rpc(proxy, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t"}})["result"]
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"]["tools"] == {"listChanged": False} and "resources" in result["capabilities"]
    assert result["serverInfo"]["name"] == "claude-mcp-call"
    assert rpc(proxy, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]
    assert rpc(proxy, "ping", rid=7) == {"jsonrpc": "2.0", "id": 7, "result": {}}
    assert proxy.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert proxy.handle({"jsonrpc": "2.0", "id": 3, "result": {}}) is None  # a stray response
    assert rpc(proxy, "prompts/list")["error"]["code"] == -32601
    assert handle(proxy, {"id": 1, "method": "ping"})["error"]["code"] == -32600
    assert handle(proxy, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]})["error"]["code"] == -32602
    assert rpc(proxy, "resources/templates/list")["result"] == {"resourceTemplates": []}
    batch = proxy.handle_payload([{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}])
    assert batch == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
    assert handle(proxy, [])["error"]["code"] == -32600


def test_single_server_is_unprefixed_with_full_schemas() -> None:
    proxy = Proxy(StubBackend(), only=["chat"])
    tools = rpc(proxy, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == TOOLS["chat"]
    read = tools[0]
    assert read["inputSchema"] == SCHEMA and read["description"] == "read_channel of chat"
    assert read["annotations"] == {"readOnlyHint": True} and "annotations" not in tools[1]


def test_multiple_servers_and_builtins_are_prefixed() -> None:
    backend = StubBackend()
    proxy = Proxy(backend, only=["chat", "docs"])
    assert names(proxy) == [*(f"chat__{t}" for t in TOOLS["chat"]), *(f"docs__{t}" for t in TOOLS["docs"])]
    result = rpc(proxy, "tools/call", {"name": "docs__search", "arguments": {"q": 1}})["result"]
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == {"server": "docs", "tool": "search", "input": {"q": 1}}
    # Without --only: every connected server by slug; a built-in counts as one more source.
    everything = Proxy(backend, builtins=["WebFetch", "ListMcpResourcesTool"])
    listed = names(everything)
    assert "chat__read_channel" in listed and "docs__get_page" in listed and "builtin__WebFetch" in listed
    assert not any(n.startswith("broken") for n in listed) and "builtin__ListMcpResourcesTool" not in listed
    one = Proxy(backend, only=["chat"], builtins=["WebFetch"])
    assert "builtin__WebFetch" in names(one) and "chat__read_channel" in names(one)
    out = rpc(one, "tools/call", {"name": "builtin__WebFetch", "arguments": {"url": "u"}})["result"]
    assert json.loads(out["content"][0]["text"])["server"] == ""


def test_unknown_server_is_skipped_and_logged() -> None:
    logs: list[str] = []
    proxy = Proxy(StubBackend(), only=["chat", "ghost"], log=logs.append)
    assert names(proxy)[0] == "chat__read_channel"
    assert any("ghost" in line and "unavailable" in line for line in logs)


def test_read_only_lists_and_runs_only_permitted_tools() -> None:
    backend = StubBackend()
    proxy = Proxy(backend, only=["chat"], policy=ReadOnlyPolicy())
    assert names(proxy) == ["read_channel", "search"]
    error = rpc(proxy, "tools/call", {"name": "send_message", "arguments": {"channel": "c"}})["error"]
    assert error["code"] == -32602 and "blocked by --read-only" in error["message"]
    assert error["message"].startswith("unknown tool: send_message")
    assert not any(c[1] == "send_message" for c in backend.calls)
    # Config overrides apply in the proxy too.
    custom = Proxy(backend, only=["chat"], policy=ReadOnlyPolicy(allow=("chat/mystery",), deny=("search",)))
    assert names(custom) == ["read_channel", "mystery"]
    # The policy is checked again at call time, even for a tool that was listed earlier.
    loose = Proxy(backend, only=["chat"])
    loose.build()
    loose.policy = ReadOnlyPolicy()
    assert "blocked by --read-only" in rpc(loose, "tools/call", {"name": "send_message"})["error"]["message"]


def test_tool_results_images_failures_and_retry() -> None:
    backend = StubBackend()
    proxy = Proxy(backend, only=["chat"])
    image = rpc(proxy, "tools/call", {"name": "snapshot", "arguments": {}})["result"]
    assert image == {"content": [{"type": "image", "data": base64.b64encode(b"\x89PNG").decode(), "mimeType": "image/png"}],
                     "isError": False}
    failed = rpc(proxy, "tools/call", {"name": "mystery"})["result"]
    assert failed == {"content": [{"type": "text", "text": "boom"}], "isError": True}
    backend.offer_changes = 1
    assert rpc(proxy, "tools/call", {"name": "search"})["result"]["isError"] is False  # retried once
    assert rpc(proxy, "tools/call", {"name": "nope"})["error"]["message"] == "unknown tool: nope"
    assert rpc(proxy, "tools/call", {"arguments": {}})["error"]["code"] == -32602
    assert rpc(proxy, "tools/call", {"name": "search", "arguments": [1]})["error"]["code"] == -32602


def test_resources_route_to_their_server() -> None:
    backend = StubBackend()
    proxy = Proxy(backend, only=["chat", "docs"])
    resources = rpc(proxy, "resources/list")["result"]["resources"]
    assert resources == [{"uri": "chat://a", "name": "A", "mimeType": "text/plain"}, {"uri": "shared://x", "name": "X"},
                         {"uri": "docs://b", "name": "docs://b"}]
    text = rpc(proxy, "resources/read", {"uri": "shared://x"})["result"]
    assert text == {"contents": [{"uri": "shared://x", "mimeType": "text/plain", "text": "body of chat"}]}
    blob = rpc(Proxy(backend, only=["chat", "docs"]), "resources/read", {"uri": "docs://b"})["result"]  # lists first
    assert blob == {"contents": [{"uri": "docs://b", "mimeType": "application/octet-stream", "blob": "AAE="}]}
    assert rpc(proxy, "resources/read", {"uri": "nowhere://"})["error"]["code"] == -32002
    single = Proxy(backend, only=["chat"])
    assert rpc(single, "resources/read", {"uri": "missing://"})["error"]["message"] == "resource not found"
    assert rpc(single, "resources/read", {})["error"]["code"] == -32602


def test_stdio_transport_runs_requests_concurrently_and_reports_parse_errors() -> None:
    lines = [b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n', b"\n", b"{not json\n",
             b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n',
             b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"read_channel","arguments":{"channel":"c"}}}\n']
    out = io.BytesIO()
    serve_stdio(Proxy(StubBackend(), only=["chat"]), lines, out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    by_id = {r.get("id"): r for r in replies}
    assert set(by_id) == {None, 1, 2} and by_id[None]["error"]["code"] == -32700
    assert by_id[2]["result"]["isError"] is False


@pytest.mark.parametrize("spec", ["0.0.0.0:8765", "[::]:8765", "192.168.1.10:8765", "example.com:80", ":8765", "10.0.0.1"])
def test_http_refuses_non_loopback_binds(spec: str) -> None:
    with pytest.raises(ValueError, match=r"refusing to listen|needs HOST:PORT"):
        parse_bind(spec)


def test_parse_bind_loopback() -> None:
    assert parse_bind("127.0.0.1:8765") == ("127.0.0.1", 8765)
    assert parse_bind("localhost:0") == ("127.0.0.1", 0)
    assert parse_bind("[::1]:9") == ("::1", 9)
    assert parse_bind("8765") == ("127.0.0.1", 8765)
    assert parse_bind("127.0.0.2:1") == ("127.0.0.2", 1)
    with pytest.raises(ValueError, match="needs HOST:PORT"):
        parse_bind("127.0.0.1:http")
    with pytest.raises(ValueError, match="refusing"):
        HttpProxy(Proxy(StubBackend()), "0.0.0.0", 0)


@pytest.fixture
def http_proxy() -> Iterator[HttpProxy]:
    server = HttpProxy(Proxy(StubBackend(), only=["chat"], policy=ReadOnlyPolicy()), "127.0.0.1", 0).start()
    try:
        yield server
    finally:
        server.close()


def post(server: HttpProxy, body: object, headers: dict[str, str] | None = None, method: str = "POST",
         path: str = "/mcp") -> tuple[int, dict[str, str], Any]:
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, path, body=data, headers={"Content-Type": "application/json",
                                                   "Accept": "application/json, text/event-stream", **(headers or {})})
    response = conn.getresponse()
    raw = response.read()
    conn.close()
    return response.status, dict(response.getheaders()), json.loads(raw) if raw else None


def test_streamable_http_session_flow(http_proxy: HttpProxy) -> None:
    assert http_proxy.url.startswith("http://127.0.0.1:") and http_proxy.url.endswith("/mcp")
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    status, headers, body = post(http_proxy, init)
    assert status == 200 and body["result"]["protocolVersion"] == "2025-06-18"
    sid = headers["Mcp-Session-Id"]
    session = {"Mcp-Session-Id": sid, "MCP-Protocol-Version": "2025-06-18"}
    assert post(http_proxy, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)[0] == 202
    status, _, body = post(http_proxy, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
    assert status == 200 and [t["name"] for t in body["result"]["tools"]] == ["read_channel", "search"]
    status, _, body = post(http_proxy, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                        "params": {"name": "snapshot", "arguments": {}}}, session)
    assert body["error"]["code"] == -32602  # read-only: not offered
    pings = [{"jsonrpc": "2.0", "id": 4, "method": "ping"}, {"jsonrpc": "2.0", "id": 5, "method": "ping"}]
    status, _, body = post(http_proxy, pings, session)
    assert status == 200 and [r["id"] for r in body] == [4, 5]
    assert post(http_proxy, {"jsonrpc": "2.0", "id": 6, "method": "ping"})[0] == 400  # no session
    assert post(http_proxy, {"jsonrpc": "2.0", "id": 6, "method": "ping"}, {"Mcp-Session-Id": "nope"})[0] == 404
    assert post(http_proxy, None, session, method="GET")[0] == 405
    assert post(http_proxy, None, session, method="DELETE")[0] == 200
    assert post(http_proxy, {"jsonrpc": "2.0", "id": 7, "method": "ping"}, session)[0] == 404  # session ended
    assert post(http_proxy, {"jsonrpc": "2.0", "id": 8, "method": "ping"}, path="/other")[0] == 404


def test_http_rejects_foreign_host_origin_and_bad_bodies(http_proxy: HttpProxy) -> None:
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    assert post(http_proxy, init, {"Host": "evil.example:80"})[0] == 403
    assert post(http_proxy, init, {"Origin": "https://evil.example"})[0] == 403
    assert post(http_proxy, init, {"Origin": "http://localhost:3000"})[0] == 200
    conn = http.client.HTTPConnection("127.0.0.1", http_proxy.port, timeout=10)
    conn.request("POST", "/mcp", body=b"{oops", headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    assert response.status == 400 and json.loads(response.read())["error"]["code"] == -32700
    conn.close()


def test_http_bearer_token() -> None:
    server = HttpProxy(Proxy(StubBackend(), only=["chat"]), "127.0.0.1", 0, token="s3cret").start()
    try:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        status, headers, _ = post(server, init)
        assert status == 401 and headers["WWW-Authenticate"] == "Bearer"
        assert post(server, init, {"Authorization": "Bearer wrong"})[0] == 401
        assert post(server, init, {"Authorization": "Bearer s3cret"})[0] == 200
    finally:
        server.close()


# --- End to end: `cmcp mcp` as a subprocess against the fake Claude Code ------------------------------------


def _env(fake_claude: tuple[str, ...]) -> dict[str, str]:
    env = dict(os.environ)
    env["CMCP_CLAUDE"] = " ".join(fake_claude)
    return env


class StdioClient:
    def __init__(self, *args: str, env: dict[str, str]):
        self.proc = subprocess.Popen([sys.executable, "-m", "claude_mcp_call", *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.next_id = 0

    def request(self, method: str, params: dict[str, object] | None = None) -> dict:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        assert self.proc.stdout is not None
        reply = json.loads(self.proc.stdout.readline())
        assert reply["id"] == self.next_id
        return reply

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def close(self) -> int:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        return self.proc.wait(timeout=30)


def test_stdio_end_to_end(isolated_home: Path, fake_claude: tuple[str, ...]) -> None:
    (isolated_home / ".claude").mkdir()
    client = StdioClient("mcp", "--no-daemon", "--only", "echo", "--read-only", env=_env(fake_claude))
    try:
        init = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "pytest", "version": "1"}})
        assert init["result"]["protocolVersion"] == "2025-06-18"
        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = [t["name"] for t in client.request("tools/list")["result"]["tools"]]
        assert tools == ["whoami"]  # every other echo tool fails closed in read-only mode
        result = client.request("tools/call", {"name": "whoami", "arguments": {}})["result"]
        assert result == {"content": [{"type": "text", "text": "default"}], "isError": False}
        assert client.request("tools/call", {"name": "echo", "arguments": {}})["error"]["code"] == -32602
        assert client.request("resources/list")["result"]["resources"] == [{"uri": "file:///a", "name": "file:///a"}]
        assert client.request("resources/read", {"uri": "file:///a"})["result"]["contents"][0]["text"] == "resource body"
    finally:
        assert client.close() == 0


def test_stdio_end_to_end_images_and_prefixes(isolated_home: Path, fake_claude: tuple[str, ...]) -> None:
    (isolated_home / ".claude").mkdir()
    client = StdioClient("mcp", "--no-daemon", "--only", "echo,echo-claudeai", env=_env(fake_claude))
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18"})
        tools = [t["name"] for t in client.request("tools/list")["result"]["tools"]]
        assert "echo__image" in tools and "echo-claudeai__echo" in tools
        image = client.request("tools/call", {"name": "echo__image", "arguments": {}})["result"]
        assert image["content"] == [{"type": "image", "data": base64.b64encode(b"LOSSY").decode(), "mimeType": "image/png"}]
        echoed = client.request("tools/call", {"name": "echo-claudeai__echo", "arguments": {"n": 1}})["result"]
        assert echoed["content"][0]["text"] == '{"n": 1}'
        failed = client.request("tools/call", {"name": "echo__fail", "arguments": {}})["result"]
        assert failed == {"content": [{"type": "text", "text": "boom"}], "isError": True}
    finally:
        assert client.close() == 0


def test_http_end_to_end(isolated_home: Path, fake_claude: tuple[str, ...]) -> None:
    (isolated_home / ".claude").mkdir()
    refused = subprocess.run([sys.executable, "-m", "claude_mcp_call", "mcp", "--http", "0.0.0.0:0"], env=_env(fake_claude),
                             capture_output=True, text=True, timeout=30, check=False)
    assert refused.returncode == 2 and "refusing to listen on '0.0.0.0'" in refused.stderr
    proc = subprocess.Popen([sys.executable, "-m", "claude_mcp_call", "mcp", "--no-daemon", "--only", "echo", "--http", "127.0.0.1:0"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(fake_claude), text=True)
    try:
        assert proc.stderr is not None
        line = proc.stderr.readline()
        assert "serving MCP (Streamable HTTP) at http://127.0.0.1:" in line
        port = int(line.rsplit(":", 1)[1].split("/")[0])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

        def call(body: dict, sid: str | None = None) -> tuple[http.client.HTTPResponse, dict]:
            conn.request("POST", "/mcp", json.dumps(body), {"Content-Type": "application/json", **({"Mcp-Session-Id": sid} if sid else {})})
            response = conn.getresponse()
            return response, json.loads(response.read())

        response, body = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        sid = response.getheader("Mcp-Session-Id")
        assert body["result"]["serverInfo"]["name"] == "claude-mcp-call" and sid
        _, body = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo", "arguments": {"x": True}}}, sid)
        assert body["result"]["content"] == [{"type": "text", "text": '{"x": true}'}]
        conn.close()
    finally:
        proc.terminate()
        assert proc.wait(timeout=30) == 0
