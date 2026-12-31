import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from portable import kill

import claude_mcp_call
from claude_mcp_call import Answer, Call, Client, Image, OfferChanged, ToolFailed, ToolSpec, stop_daemon
from claude_mcp_call import client as client_module
from claude_mcp_call.daemon import decode_outcome, encode_outcome
from claude_mcp_call.system import pid_alive as _pid_alive


@pytest.fixture
def home(isolated_home: Path) -> Path:
    """The isolated HOME (see conftest) with one default profile."""
    (isolated_home / ".claude").mkdir()
    return isolated_home


@pytest.fixture(params=[False, True], ids=["direct", "daemon"])
def c(request: pytest.FixtureRequest, home: Path, fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> Iterator[Client]:
    root = Path(tempfile.mkdtemp(prefix="cmcp"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    sock = root / "claude-mcp-call" / "daemon.sock"
    with Client(daemon=request.param, claude=fake_claude, builtin_tools=["WebFetch"], timeout=20, connect_timeout=10) as client:
        yield client
    stop_daemon(sock, timeout=10)
    pid = sock.with_suffix(".pid")
    if pid.exists() and pid.read_text().strip().isdigit() and _pid_alive(int(pid.read_text())):
        kill(int(pid.read_text()))
    shutil.rmtree(root, ignore_errors=True)


def test_calls_and_failures(c: Client) -> None:
    echo = c["echo"]
    assert echo.echo(text="hi") == '{"text": "hi"}'
    assert echo.echo({"a": 1}, b=2) == '{"a": 1, "b": 2}'
    assert echo["echo"](x=True) == '{"x": true}'
    assert echo.run("echo", {"input": 1}) == '{"input": 1}'
    assert c.call("echo", "echo", {"n": 1}) == '{"n": 1}'
    assert c["echo-claudeai"].echo(c=1) == '{"c": 1}'  # slug of the connector that clashes with `echo`
    assert c["claude.ai Echo"].echo(c=2) == '{"c": 2}'  # exact name
    out = c.call_each([echo.call("echo", n=1), echo.call("fail"), Call("locked", "x", {}), Call("ghost", "x", {}),
                       echo.call("nope"), echo.empty.call()])
    assert out[0] == '{"n": 1}' and out[5] == ""
    reasons = {i: a.reason for i, a in enumerate(out) if isinstance(a, ToolFailed)}
    assert reasons[1] == "boom"
    assert "claude mcp login locked" in reasons[2]
    assert "unknown server 'ghost'" in reasons[3]
    assert "has no tool 'nope'" in reasons[4]
    with pytest.raises(ToolFailed, match="boom"):
        c.call_many([echo.call("echo"), echo.call("fail")])
    with pytest.raises(TypeError):
        echo.echo(bad=object())
    assert c.call_each([]) == []


def test_images_resources_and_builtins(c: Client) -> None:
    image = c["echo"].image()
    assert isinstance(image, Answer) and [(i.media_type, i.data) for i in image.images] == [("image/png", b"LOSSY")]
    assert [(i.media_type, i.data) for i in c["echo"].lossless().images] == [("image/png", b"ORIGINAL")]
    assert c["echo"].big() == "x" * 60_000
    assert '"uri": "file:///a"' in c["echo"].resources()
    assert "resource body" in c["echo"].read_resource("file:///a")
    assert "file:///a" in c.list_resources()
    assert c.builtin("WebFetch", {"url": "https://example.invalid", "prompt": "raw"}) == "# Fake Page\n\nhello"


def test_discovery(c: Client) -> None:
    spec = c["echo"].schema("echo")
    assert isinstance(spec, ToolSpec) and spec.server == "echo" and spec.wire_name == "mcp__echo__echo"
    assert spec.read_only is True and spec.input_schema["properties"] == {"text": {"type": "string"}}
    assert c["echo"].sleep.schema().name == "sleep"
    assert {s.name for s in c["echo"].tools()} >= {"echo", "image", "sleep", "fail"}
    assert {s.name for s in c.tools("")} == {"ListMcpResourcesTool", "ReadMcpResourceTool", "WebFetch"}
    with pytest.raises(claude_mcp_call.RegistryError, match="no tool 'nope'"):
        c.schema("echo", "nope")
    entries = {e.slug: e for e in c.servers()}
    assert entries["echo"].status == "connected" and entries["echo"].profile.name == "default"
    assert {"echo", "sleep"} <= {s.name for s in entries["echo"].tools}  # the same full entries in both modes
    assert entries["locked"].status == "needs-auth" and "claude mcp login locked" in (entries["locked"].diagnostic or "")
    assert {"echo-extra", "echo-claudeai", "slow"} <= set(entries)
    assert "mcp__echo__echo" not in entries["echo"].info.tool_names and "echo" in entries["echo"].info.tool_names
    status = c.status()
    assert status["workers"] == 1


def test_coalesce_ttl_default_of_a_client(home: Path, fake_claude: tuple[str, ...], tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    with Client(daemon=False, claude=fake_claude, coalesce_ttl=30, timeout=20, connect_timeout=10) as c:
        assert c["echo"].echo(q=1) == c["echo"].echo(q=1) == '{"q": 1}'
        assert c["echo"].echo(q=2) == '{"q": 2}'
        assert c.call("echo", "echo", {"q": 1}, coalesce_ttl=0) == '{"q": 1}'  # opt out per call
    assert [line.split()[1] for line in log.read_text().splitlines()] == ["mcp__echo__echo"] * 3


def test_outcomes_roundtrip_the_wire() -> None:
    answer = Answer("t", (Image("image/png", b"\x00\xff"),))
    back = decode_outcome(encode_outcome(answer))
    assert isinstance(back, Answer) and back == "t" and back.images == answer.images
    failed = decode_outcome(encode_outcome(OfferChanged(Call("s", "t", {"a": 1}), "changed")))
    assert isinstance(failed, OfferChanged) and failed.reason == "changed" and failed.call == Call("s", "t", {"a": 1})


def test_module_level_calls_use_the_default_client(home: Path, fake_claude: tuple[str, ...],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as direct:
        monkeypatch.setattr(client_module, "_default", direct)
        assert claude_mcp_call.call("echo", "echo", text="m") == '{"text": "m"}'
        assert claude_mcp_call.call_many([Call("echo", "echo", {"a": 1})]) == ['{"a": 1}']
        assert isinstance(claude_mcp_call.call_each([Call("echo", "fail", {})])[0], ToolFailed)


def test_exact_calls_never_follow_an_alias_or_slug(c: Client) -> None:
    entry = c.resolve("echo-claudeai")
    assert entry.name == "claude.ai Echo" and entry.slug == "echo-claudeai" and {s.name for s in entry.tools} == {"echo"}
    assert c.resolve("echo").name == "echo"
    assert c.call("claude.ai Echo", "echo", {"x": 1}, exact=True) == '{"x": 1}'
    out = c.call_each([Call("echo-claudeai", "echo", {}), Call("", "ListMcpResourcesTool", {"server": "echo-claudeai"})],
                      exact=True)
    assert all(isinstance(o, ToolFailed) and "unknown server 'echo-claudeai'" in o.reason for o in out)
    assert '"server": "echo"' in c.call("", "ListMcpResourcesTool", {"server": "echo"}, exact=True)


def test_exact_binding_beats_a_config_alias(home: Path, fake_claude: tuple[str, ...], tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config" / "claude-mcp-call" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"aliases": {"echo": "claude.ai Echo"}}')
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as client:
        assert client.resolve("echo").name == "claude.ai Echo"
        failed = client.call_each([Call("echo", "whoami", {})])[0]
        assert isinstance(failed, ToolFailed) and "'claude.ai Echo' has no tool 'whoami'" in failed.reason  # the alias
        assert client.call("echo", "whoami", exact=True) == "default"  # the exact name reaches the server `echo`


def test_a_relative_call_profile_works_in_both_modes(c: Client, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    monkeypatch.chdir(home)
    out = c.call_each([Call("echo", "whoami", {}, "./.claude-work"), Call("echo", "whoami", {}, str(work))])
    assert out == [str(work.resolve()), str(work.resolve())]
    assert c.call("echo", "whoami", profile="./.claude-work", exact=True) == str(work.resolve())


def test_public_exports() -> None:
    for name in ("Client", "Server", "Call", "Answer", "Image", "ToolSpec", "ServerInfo", "ToolFailed", "ModelWasCalled",
                 "call", "call_many", "call_each", "verify"):
        assert name in claude_mcp_call.__all__ and hasattr(claude_mcp_call, name)
    assert not hasattr(claude_mcp_call, "session") and not hasattr(claude_mcp_call, "SESSIONS")
