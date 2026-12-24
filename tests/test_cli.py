import ast
import base64
import io
import json
import os
import shutil
import signal
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from claude_mcp_call import Answer, Call, Client, DaemonError, OfferChanged, ToolSpec, cli, stop_daemon
from claude_mcp_call.daemon import _pid_alive
from claude_mcp_call.proxy import Proxy
from claude_mcp_call.stubs import class_name, emit_pyi


class Run:
    def __init__(self, code: int, out: str, err: str):
        self.code, self.out, self.err = code, out, err

    def json(self) -> Any:
        return json.loads(self.out)


class TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def home(isolated_home: Path, fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> Path:
    (isolated_home / ".claude").mkdir()
    monkeypatch.setenv("CMCP_CLAUDE", " ".join(fake_claude))
    return isolated_home


def cmcp(*argv: str, stdin: str = "", tty: bool = False, daemon: bool = False) -> Run:
    out = TTY() if tty else io.StringIO()
    err = io.StringIO()
    args = list(argv) if daemon else ["--no-daemon", *argv]
    code = cli.main(args, stdout=out, stderr=err, stdin=io.StringIO(stdin))
    return Run(code, out.getvalue(), err.getvalue())


def test_overview_version_and_usage(home: Path) -> None:
    run = cmcp()
    assert run.code == 0 and "usage: cmcp" in run.out and "emit-pyi" in run.out and "--read-only" in run.out
    assert cmcp("--version").out.startswith("claude-mcp-call ")
    assert cmcp("--help").code == 0
    bad = cmcp("echo")
    assert bad.code == 2 and "cmcp echo <tool>" in bad.err
    assert cmcp("--bogus").code == 2
    assert cmcp("tools").code == 2  # argparse: missing server
    assert cmcp("help").code == 0


def test_ls_and_tools(home: Path) -> None:
    rows = cmcp("--json", "ls").json()
    assert isinstance(rows, list)
    by_slug = {r["slug"]: r for r in rows}
    assert by_slug["echo"]["status"] == "connected" and by_slug["echo"]["tools"] >= 10
    assert "claude mcp login locked" in by_slug["locked"]["diagnostic"]
    piped = cmcp("ls").out.splitlines()
    assert "echo\tconnected\tdefault" in piped[0]
    tty = cmcp("ls", tty=True).out
    assert tty.startswith("SERVER") and "! locked" in tty

    names = [line.split("\t")[0] for line in cmcp("tools", "echo").out.splitlines()]
    assert {"echo", "image", "fail", "whoami"} <= set(names)
    assert cmcp("tools", "echo", "--search", "WHOAMI").out.startswith("whoami\t")
    read_only = cmcp("tools", "echo", "--read-only", tty=True)
    assert read_only.out.split() [0] == "whoami" and "blocked by --read-only" in read_only.err
    specs = cmcp("tools", "echo", "--read-only", "--json").json()
    assert specs == [{"name": "whoami", "server": "echo", "wire_name": "mcp__echo__whoami", "description": "tool mcp__echo__whoami",
                      "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}}, "read_only": False,
                      "read_only_verdict": "allowed: read-only name 'whoami'"}]
    builtins = [line.split("\t")[0] for line in cmcp("--builtin", "WebFetch", "tools", "builtin").out.splitlines()]
    assert builtins == ["ListMcpResourcesTool", "ReadMcpResourceTool", "WebFetch"]
    params_piped = cmcp("tools", "echo", "--params", "--search", "WHOAMI")
    assert params_piped.code == 0 and params_piped.out.startswith("whoami(text?: string)\t")
    params_tty = cmcp("tools", "echo", "--params", "--read-only", tty=True)
    assert params_tty.code == 0 and "whoami(text?: string)\n  " in params_tty.out
    assert "blocked by --read-only" in params_tty.err
    assert cmcp("tools", "ghost").code == 1


def test_tool_signature_formatting() -> None:
    from claude_mcp_call.engine import ToolSpec

    empty = ToolSpec(server="s", name="ping", wire_name="mcp__s__ping", description="", input_schema={"type": "object"})
    assert cli._tool_signature(empty) == "ping()"
    rich = ToolSpec(server="s", name="navigate", wire_name="mcp__s__navigate", description="", input_schema={
        "type": "object",
        "required": ["url", "tabId"],
        "properties": {
            "tabId": {"type": "integer"},
            "url": {"type": "string"},
            "mode": {"type": "string", "enum": ["fast", "full"]},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
    })
    assert cli._tool_signature(rich) == 'navigate(url: string, tabId: integer, mode?: "fast" | "full", tags?: array of string)'


def test_help(home: Path) -> None:
    run = cmcp("help", "echo", "echo", tty=True)
    assert run.code == 0
    assert run.out.startswith("echo  (echo)") and "text  string  optional" in run.out
    assert "Read-only mode: blocked" in run.out and "Example: cmcp echo echo" in run.out
    spec = cmcp("--json", "help", "echo", "whoami").json()
    assert isinstance(spec, dict) and spec["read_only_mode"] == {
        "allowed": True, "reason": "allowed: read-only name 'whoami'", "always": False}
    missing = cmcp("help", "echo", "nope")
    assert missing.code == 1 and "has no tool 'nope'" in missing.err


def test_direct_calls_coerce_and_render(home: Path, tmp_path: Path) -> None:
    body = tmp_path / "body.txt"
    body.write_text("from a file")
    run = cmcp("echo", "echo", "text=hi", "n:=3", "flag:=true", "tags:=[\"a\"]", f"body=@{body}")
    assert run.code == 0
    assert json.loads(run.out) == {"text": "hi", "n": 3, "flag": True, "tags": ["a"], "body": "from a file"}
    assert run.out == '{"body": "from a file", "flag": true, "n": 3, "tags": ["a"], "text": "hi"}'  # raw when piped
    assert cmcp("echo", "echo", '{"raw": [1]}').out == '{"raw": [1]}'
    assert cmcp("echo", "echo", "-", stdin='{"piped": true}').out == '{"piped": true}'
    assert cmcp("call", "echo", "echo", "x=1").out == '{"x": "1"}'
    assert cmcp("echo", "echo", "text=hi", tty=True).out == '{\n  "text": "hi"\n}\n'  # pretty on a TTY
    envelope = cmcp("--json", "echo", "echo", "text=hi").json()
    assert isinstance(envelope, dict) and envelope["ok"] is True and envelope["text"] == '{"text": "hi"}'
    assert envelope["meta"]["server"] == "echo" and envelope["meta"]["tool"] == "echo" and envelope["images"] == []
    usage = cmcp("echo", "echo", "positional")
    assert usage.code == 2 and "expected key=value" in usage.err


def test_failures_and_read_only_calls(home: Path) -> None:
    failed = cmcp("echo", "fail")
    assert failed.code == 1 and failed.err == "error: boom\n" and failed.out == ""
    envelope = cmcp("--json", "echo", "fail").json()
    assert envelope == {"ok": False, "error": "boom", "type": "ToolFailed", "meta": {"server": "echo", "tool": "fail"}}
    blocked = cmcp("--read-only", "echo", "echo", "text=x")
    assert blocked.code == 1 and "blocked by --read-only" in blocked.err
    assert cmcp("--read-only", "echo", "whoami").out == "default"
    needs_login = cmcp("locked", "hi")
    assert needs_login.code == 1 and "claude mcp login locked" in needs_login.err
    unknown = cmcp("ghost", "x")
    assert unknown.code == 1 and "unknown server 'ghost'" in unknown.err


def test_images(home: Path, tmp_path: Path) -> None:
    shown = cmcp("echo", "image", tty=True)
    assert "1 image(s) not shown (image/png 5 bytes)" in shown.err
    envelope = cmcp("--json", "echo", "image").json()
    assert isinstance(envelope, dict) and envelope["images"] == [{"media_type": "image/png", "bytes": 5,
                                                                  "data": base64.b64encode(b"LOSSY").decode()}]
    folder = tmp_path / "imgs"
    saved = cmcp("--save-images", str(folder), "echo", "image")
    assert (folder / "image-1.png").read_bytes() == b"LOSSY" and "saved image:" in saved.err
    again = cmcp("--json", "--save-images", str(folder), "echo", "lossless").json()
    assert isinstance(again, dict) and again["images"][0]["path"].endswith("lossless-1.png")
    assert (folder / "lossless-1.png").read_bytes() == b"ORIGINAL"
    cmcp("--save-images", str(folder), "echo", "image")
    assert (folder / "image-1-2.png").exists()  # never overwrites


def test_builtin_resources(home: Path) -> None:
    assert cmcp("builtin", "WebFetch", "url=https://example.invalid", "prompt=raw").out == "# Fake Page\n\nhello"
    assert cmcp("builtin", "Nope").code == 1
    listing = cmcp("resources", "echo")
    assert json.loads(listing.out) == [{"uri": "file:///a", "server": "echo"}]
    assert "file:///a" in cmcp("resources", tty=True).out
    data = cmcp("--json", "resources").json()
    assert isinstance(data, dict) and data["resources"] == [{"uri": "file:///a", "name": "file:///a"}]
    assert "resource body" in cmcp("resource", "echo", "file:///a").out


def test_batch_jsonl(home: Path, tmp_path: Path) -> None:
    lines = [
        {"id": "a", "server": "echo", "tool": "echo", "input": {"n": 1}},
        {"server": "echo", "tool": "fail"},
        {"server": "echo", "tool": "image"},
        {"id": 4, "tool": "WebFetch", "arguments": {"url": "https://x.invalid", "prompt": "raw"}},
        {"server": "ghost", "tool": "x"},
        "not an object",
        {"server": "echo"},
    ]
    text = "\n".join(json.dumps(line) for line in lines) + "\n\n{broken\n"
    run = cmcp("batch", stdin=text)
    assert run.code == 1
    out = [json.loads(line) for line in run.out.splitlines()]
    assert len(out) == 8 and [o["line"] for o in out] == [1, 2, 3, 4, 5, 6, 7, 9]
    assert out[0] == {"line": 1, "id": "a", "ok": True, "text": '{"n": 1}', "images": []}
    assert out[1] == {"line": 2, "ok": False, "error": "boom", "type": "ToolFailed"}
    assert out[2]["images"] == [{"media_type": "image/png", "bytes": 5, "data": base64.b64encode(b"LOSSY").decode()}]
    assert out[3]["id"] == 4 and out[3]["text"] == "# Fake Page\n\nhello"
    assert "unknown server 'ghost'" in out[4]["error"]
    assert out[5]["type"] == "UsageError" and out[6]["type"] == "UsageError" and "invalid JSON" in out[7]["error"]
    ok_file = tmp_path / "calls.jsonl"
    ok_file.write_text(json.dumps({"server": "echo", "tool": "whoami"}) + "\n")
    assert cmcp("batch", str(ok_file)).code == 0
    read_only = [json.loads(line) for line in cmcp("--read-only", "batch", str(ok_file), stdin="").out.splitlines()]
    assert read_only[0]["ok"] is True
    blocked = cmcp("--read-only", "batch", stdin=json.dumps({"server": "echo", "tool": "echo"}))
    assert blocked.code == 1 and "blocked by --read-only" in json.loads(blocked.out)["error"]


def test_emit_pyi(home: Path, tmp_path: Path) -> None:
    run = cmcp("emit-pyi", "echo")
    assert run.code == 0 and "class Echo(Protocol):" in run.out
    assert "    def echo(self, *, text: str = ...) -> Answer:" in run.out
    namespace: dict[str, object] = {}
    exec(compile(run.out, "echo.pyi", "exec"), namespace)  # a valid module that imports
    assert "Echo" in namespace
    target = tmp_path / "echo_tools.pyi"
    assert cmcp("emit-pyi", "echo", "-o", str(target)).code == 0 and target.read_text() == run.out


def test_emit_pyi_types() -> None:
    schema = {"type": "object", "required": ["channel_id", "kind"], "properties": {
        "channel_id": {"type": "string", "description": "The channel.\nSecond line."},
        "limit": {"type": "integer", "default": 10},
        "kind": {"type": "string", "enum": ["a", "b"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "maybe": {"type": ["boolean", "null"]},
    }}
    specs = [ToolSpec("plugin:chat:chat", "read_channel", "w", 'Read a channel. Has """quotes""" and \\ slashes.', schema),
             ToolSpec("plugin:chat:chat", "odd-name", "w", "", {}),
             ToolSpec("plugin:chat:chat", "weird_params", "w", "", {"properties": {"not ok": {"type": "string"}, "class": {}}}),
             ToolSpec("plugin:chat:chat", "bare", "w", "", {})]
    text = emit_pyi("chat-2", specs)
    tree = ast.parse(text)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))
    assert cls.name == "Chat2"
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    assert set(methods) == {"read_channel", "weird_params", "bare"}
    assert ("def read_channel(self, *, channel_id: str, kind: Literal['a', 'b'], limit: int = ..., tags: list[str] = ..., "
            "maybe: bool | None = ...) -> Answer:") in text
    assert "def weird_params(self, input: Mapping[str, Any] | None = None, /, **kwargs: Any) -> Answer:" in text
    assert "def bare(self) -> Answer:" in text
    assert "channel_id: The channel. Second line." in text
    assert "(call them as srv[name](...)): odd-name" in text
    assert str(ast.get_docstring(methods["read_channel"])).startswith('Read a channel. Has """quotes""" and \\ slashes.')
    assert class_name("365") == "Server365" and class_name("microsoft-365") == "Microsoft365"
    exec(compile(emit_pyi("empty", []), "empty.pyi", "exec"), {})


def test_doctor_and_daemon_commands(home: Path) -> None:
    report = cmcp("--json", "doctor").json()
    assert isinstance(report, dict) and report["ok"] is True
    checks = {c["check"]: c for c in report["checks"]}
    assert checks["claude"]["ok"] and checks["config"]["ok"] and checks["servers"]["ok"]
    assert checks["daemon"]["detail"] == "not running (starts on first use)"
    assert checks["server locked"]["ok"] is False and checks["server locked"]["fatal"] is False
    text = cmcp("doctor").out
    assert "ok    python" in text and "warn  server locked" in text and "SERVER" in text
    status = cmcp("daemon", "status")
    assert status.code == 1 and "not running" in status.err
    assert cmcp("daemon", "stop").out == "not running\n"
    assert cmcp("daemon", "refresh").code == 0


def test_doctor_fails_on_bad_config_or_missing_claude(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config" / "claude-mcp-call" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"nope": 1}')
    bad = cmcp("doctor")
    assert bad.code == 1 and "FAIL  config" in bad.out and "unknown keys: nope" in bad.out
    config.unlink()
    monkeypatch.setenv("CMCP_CLAUDE", "definitely-not-claude-xyz")
    missing = cmcp("doctor")
    assert missing.code == 1 and "FAIL  claude" in missing.out


@pytest.fixture
def daemon_home(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix="cmcp"))  # short: the socket path must fit in sun_path
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    sock = root / "claude-mcp-call" / "daemon.sock"
    try:
        yield root
    finally:
        stop_daemon(sock, timeout=10)
        pid = sock.with_suffix(".pid")
        if pid.exists() and pid.read_text().strip().isdigit() and _pid_alive(int(pid.read_text())):
            os.kill(int(pid.read_text()), signal.SIGKILL)
        shutil.rmtree(root, ignore_errors=True)


def test_daemon_mode_calls_and_lifecycle(daemon_home: Path) -> None:
    assert cmcp("echo", "echo", "a=1", daemon=True).out == '{"a": "1"}'
    status = cmcp("--json", "daemon", "status", daemon=True).json()
    assert isinstance(status, dict) and status["running"] is True and status["workers"] >= 1
    assert "daemon pid" in cmcp("daemon", "status", daemon=True, tty=True).out
    refreshed = cmcp("--json", "daemon", "refresh", daemon=True).json()
    assert isinstance(refreshed, dict) and refreshed["generation"] == 1
    restarted = cmcp("--json", "daemon", "restart", daemon=True).json()
    assert isinstance(restarted, dict) and restarted["running"] is True and restarted["pid"] != status["pid"]
    assert cmcp("daemon", "stop", daemon=True).out == "stopped\n"
    assert cmcp("daemon", "status", daemon=True).code == 1


def test_verify_through_the_cli(home: Path) -> None:
    run = cmcp("--verify", "echo", "echo", '{"text": "probe"}')
    assert run.code == 0, run.err
    assert "1. ok trap" in run.out and "4. ok probe" in run.out and "ok: $0" in run.out
    assert cmcp("--verify", "echo").code == 2


def write_config(tmp_path: Path, data: dict[str, object]) -> None:
    path = tmp_path / "config" / "claude-mcp-call" / "config.json"  # XDG_CONFIG_HOME of the isolated home
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def executed(log: Path) -> list[str]:
    return [line.split()[1] for line in log.read_text().splitlines()] if log.exists() else []


def test_read_only_rejects_unknown_actions(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    listed = [line.split("\t")[0] for line in cmcp("--read-only", "tools", "echo").out.splitlines()]
    assert listed == ["whoami"]  # mark_as_read contains `read`, but not as its leading verb
    blocked = cmcp("--read-only", "echo", "mark_as_read")
    assert blocked.code == 1 and "blocked by --read-only" in blocked.err and "does not start with a read prefix" in blocked.err
    row = json.loads(cmcp("--read-only", "batch", stdin=json.dumps({"server": "echo", "tool": "mark_as_read"})).out)
    assert row["ok"] is False and "blocked by --read-only" in row["error"]
    assert "mcp__echo__mark_as_read" not in executed(log)
    assert cmcp("echo", "mark_as_read").out == "marked"  # without --read-only it runs


def test_a_server_outside_the_list_is_neither_listed_nor_callable(home: Path, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"servers": ["locked"]})
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    assert [line.split("\t")[0] for line in cmcp("ls").out.splitlines()] == ["locked"]
    refused = cmcp("echo", "whoami")
    assert refused.code == 1 and "unknown server 'echo'" in refused.err
    row = json.loads(cmcp("batch", stdin=json.dumps({"server": "echo", "tool": "whoami"})).out)
    assert row["ok"] is False and not any(name.startswith("mcp__") for name in executed(log))


def test_an_always_read_only_server_needs_no_flag(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"aliases": {"short": "echo"}, "read_only": {"servers": ["echo"]}})
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    assert cmcp("echo", "whoami").out == "default"
    for name in ("echo", "short"):
        blocked = cmcp(name, "mark_as_read")
        assert blocked.code == 1 and "blocked by read_only.servers in the config" in blocked.err
        row = json.loads(cmcp("batch", stdin=json.dumps({"server": name, "tool": "mark_as_read"})).out)
        assert row["ok"] is False and "blocked by read_only.servers" in row["error"]
    assert "mcp__echo__mark_as_read" not in executed(log)
    listed = cmcp("tools", "echo", tty=True)
    assert listed.out.split()[0] == "whoami" and "blocked by read_only.servers in the config" in listed.err
    assert "always on for this server" in cmcp("help", "echo", "whoami").out


def test_batch_applies_the_direct_call_policy_through_aliases(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"aliases": {"short": "echo"}, "read_only": {"deny": ["echo/whoami"]}})
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    direct = cmcp("--read-only", "short", "whoami")
    assert direct.code == 1 and "blocked by config read_only.deny 'echo/whoami'" in direct.err
    rows = [{"server": "short", "tool": "whoami"}, {"server": "echo", "tool": "whoami"}, {"server": "short", "tool": "nope"}]
    out = [json.loads(line) for line in cmcp("--read-only", "batch", stdin="\n".join(map(json.dumps, rows))).out.splitlines()]
    assert [o["ok"] for o in out] == [False, False, False]
    assert "read_only.deny 'echo/whoami'" in out[0]["error"] and "read_only.deny 'echo/whoami'" in out[1]["error"]
    assert "has no tool 'nope'" in out[2]["error"] and out[2]["type"] == "RegistryError"
    assert "mcp__echo__whoami" not in executed(log)
    assert json.loads(cmcp("batch", stdin=json.dumps(rows[0])).out)["text"] == "default"  # the alias resolves


def test_resource_commands_obey_the_policy(home: Path, tmp_path: Path) -> None:
    write_config(tmp_path, {"read_only": {"deny": ["echo/ListMcpResourcesTool", "ReadMcpResourceTool"]}})
    listing = cmcp("--read-only", "resources", "echo")
    assert listing.code == 1 and "blocked by config read_only.deny 'echo/ListMcpResourcesTool'" in listing.err
    merged = cmcp("--read-only", "--json", "resources")
    raw = json.loads(merged.json()["text"])
    assert raw and all(item["server"] != "echo" for item in raw) and "skipped" in merged.err
    for argv in (("resource", "echo", "file:///a"), ("builtin", "ReadMcpResourceTool", "server=echo", "uri=file:///a"),
                 ("builtin", "ListMcpResourcesTool", "server=echo")):
        run = cmcp("--read-only", *argv)
        assert run.code == 1 and "blocked by" in run.err, argv
    assert '"server": "claude.ai Echo"' in cmcp("--read-only", "builtin", "ListMcpResourcesTool", "server=echo-claudeai").out
    assert "resource body" in cmcp("resource", "echo", "file:///a").out  # without --read-only


def test_mcp_refuses_an_explicit_empty_only(home: Path) -> None:
    for argv in (("mcp", "--only", ""), ("mcp", "--only", ","), ("mcp", "--only", " , ", "--http", "127.0.0.1:0")):
        run = cmcp(*argv)
        assert run.code == 2 and "--only names no server" in run.err, argv


def test_verify_honours_read_only_and_secondary_slugs(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    blocked = cmcp("--read-only", "--verify", "echo", "echo")
    assert blocked.code == 1 and "probe echo/echo is blocked by --read-only" in blocked.err and "4. ok probe" not in blocked.out
    assert executed(log) == []  # checked on the resolved identity before it runs
    write_config(tmp_path, {"read_only": {"deny": ["ListMcpResourcesTool"]}})
    allowed = cmcp("--read-only", "--verify", "echo", "whoami")
    assert allowed.code == 0, allowed.err
    assert "4. ok probe: ListMcpResourcesTool skipped (blocked by --read-only); echo/whoami" in allowed.out
    secondary = cmcp("--verify", "echo-claudeai", "echo", '{"n": 1}')
    assert secondary.code == 0, secondary.err
    assert "claude.ai Echo/echo" in secondary.out


def test_doctor_reports_a_failing_claude(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_VERSION_FAIL", "1")
    monkeypatch.setenv("CMCP_MCP_TOKEN", "proxy-bearer")
    run = cmcp("doctor")
    assert run.code == 1 and "FAIL  claude" in run.out and "exited 4" in run.out


def test_emit_pyi_escapes_any_description() -> None:
    tricky = ['Return "ready"', "ends with a backslash \\", 'has """ triple', "multi\nline\n\twith tab", "'single'", "\x00nul"]
    specs = [ToolSpec("s", f"t{i}", "w", d, {"properties": {"a": {"type": "string", "description": d}}}) for i, d in enumerate(tricky)]
    text = emit_pyi("s", specs)
    tree = ast.parse(text)
    compile(text, "s.pyi", "exec")
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))
    docs = [ast.get_docstring(m, clean=False) for m in cls.body if isinstance(m, ast.FunctionDef)]
    assert [str(d).split("\n\nArgs:")[0] for d in docs] == [d.strip() for d in tricky]


@pytest.fixture
def two_profiles(home: Path) -> Path:
    """`work` has `echo` and `Echo`: there `Echo` keeps the slug `echo` and `echo` becomes `echo-user`, so the key
    `echo-user` resolves only in work, to a server name (`echo`) that the default profile also has."""
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    (work / "fake.json").write_text(json.dumps({"extra": ["Echo"]}))
    return work.resolve()


def test_calls_stay_in_the_profile_they_resolved_in(two_profiles: Path) -> None:
    assert cmcp("echo", "whoami").out == "default"
    assert cmcp("echo-user", "whoami").out == str(two_profiles)
    assert cmcp("--read-only", "echo-user", "whoami").out == str(two_profiles)
    rows = [{"server": "echo-user", "tool": "whoami"}, {"server": "echo", "tool": "whoami"}]
    out = [json.loads(line)["text"] for line in cmcp("batch", stdin="\n".join(map(json.dumps, rows))).out.splitlines()]
    assert out == [str(two_profiles), "default"]
    listed = json.loads(cmcp("builtin", "ListMcpResourcesTool", "server=echo-user").out)
    assert listed == [{"uri": "file:///a", "server": "echo"}]


def test_calls_stay_in_their_profile_through_the_daemon(two_profiles: Path, daemon_home: Path) -> None:
    assert cmcp("echo-user", "whoami", daemon=True).out == str(two_profiles)
    rows = [{"server": "echo-user", "tool": "whoami"}, {"server": "echo", "tool": "whoami"}]
    out = [json.loads(line)["text"] for line in cmcp("batch", stdin="\n".join(map(json.dumps, rows)), daemon=True).out.splitlines()]
    assert out == [str(two_profiles), "default"]


def test_proxy_calls_stay_in_their_profile(two_profiles: Path, fake_claude: tuple[str, ...]) -> None:
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as client:
        proxy = Proxy(client, only=["echo-user", "echo"], log=lambda _: None)
        def text(name: str) -> Any:
            reply: Any = proxy.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}})
            return reply["result"]["content"][0]["text"]

        assert text("echo-user__whoami") == str(two_profiles)
        assert text("echo__whoami") == "default"


def test_read_only_resource_tools_need_a_server(home: Path, tmp_path: Path) -> None:
    write_config(tmp_path, {"read_only": {"deny": ["echo/ListMcpResourcesTool"]}})
    run = cmcp("--read-only", "builtin", "ListMcpResourcesTool")
    assert run.code == 1 and "needs a server input" in run.err
    run = cmcp("--read-only", "builtin", "ReadMcpResourceTool", "uri=file:///a")  # its schema requires server
    assert run.code == 2 and "missing required parameter(s): server" in run.err
    row = json.loads(cmcp("--read-only", "batch", stdin=json.dumps({"tool": "ReadMcpResourceTool", "input": {"uri": "file:///a"}})).out)
    assert row["ok"] is False and "needs a server input" in row["error"]
    row = json.loads(cmcp("--read-only", "batch", stdin=json.dumps({"tool": "ListMcpResourcesTool"})).out)
    assert row["ok"] is False and "needs a server input" in row["error"]
    assert '"server": "echo"' in cmcp("builtin", "ListMcpResourcesTool").out  # without --read-only: unscoped


def test_batch_retry_failure_keeps_finished_rows(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[list[Call]] = []

    def call_each(self: Client, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False) -> list[object]:
        attempts.append(list(calls))
        if len(attempts) == 1:
            return [Answer("done"), OfferChanged(calls[1], "the offer changed")]
        raise DaemonError("lost the connection to the daemon")

    monkeypatch.setattr(Client, "call_each", call_each)
    rows = [{"server": "echo", "tool": "echo", "input": {"n": 1}}, {"server": "echo", "tool": "echo", "input": {"n": 2}}]
    run = cmcp("batch", stdin="\n".join(map(json.dumps, rows)))
    out = [json.loads(line) for line in run.out.splitlines()]
    assert out[0] == {"line": 1, "ok": True, "text": "done", "images": []}
    assert out[1]["ok"] is False and out[1]["type"] == "ToolFailed" and "DaemonError: lost the connection" in out[1]["error"]
    assert [len(a) for a in attempts] == [2, 1] and attempts[1][0].input == {"n": 2}
    assert run.code == 1


def test_verify_uses_the_client_profile_and_deny(two_profiles: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"default_profile": "work"})
    run = cmcp("--verify", "echo-user", "whoami")  # in work, `echo` names `Echo` and `echo-user` names `echo`
    assert run.code == 0, run.err
    assert f"echo/whoami {len(str(two_profiles))} chars" in run.out  # the work login, as a call would use
    assert cmcp("echo-user", "whoami").out == str(two_profiles)
    log = tmp_path / "exec.log"
    trap = tmp_path / "trap.json"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    monkeypatch.setenv("FAKE_TRAP_SETTINGS", str(trap))
    write_config(tmp_path, {"deny": ["echo"], "aliases": {"short": "echo"}})
    for key in ("echo", "short"):
        denied = cmcp("--verify", key, "whoami")
        assert denied.code == 1 and "turned off by deny" in denied.err, key
    assert executed(log) == []
    write_config(tmp_path, {"default_profile": "work", "deny": ["claude.ai Echo"]})
    run = cmcp("--verify", "--deny", "slow", "echo-user", "whoami")
    assert run.code == 0, run.err
    assert json.loads(trap.read_text())["deniedMcpServers"] == [{"serverName": "claude.ai Echo"}, {"serverName": "slow"}]


def test_verify_resolves_aliases_before_the_policy(home: Path, tmp_path: Path) -> None:
    write_config(tmp_path, {"aliases": {"short": "echo"}, "read_only": {"allow": ["echo/echo"]}})
    assert cmcp("--read-only", "short", "echo", "a=1").out == '{"a": "1"}'
    run = cmcp("--read-only", "--verify", "short", "echo")
    assert run.code == 0, run.err
    assert "echo/echo" in run.out
    empty = cmcp("--verify", "", "ListMcpResourcesTool", '{"server": "echo"}')
    assert empty.code == 2 and "needs an MCP server" in empty.err


def test_verify_refuses_an_unresolved_alias(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"aliases": {"echo": "missing"}})
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    direct = cmcp("--read-only", "echo", "whoami")
    assert direct.code == 1
    for argv in (("--read-only", "--verify", "echo", "whoami"), ("--verify", "echo", "whoami")):
        run = cmcp(*argv)
        assert run.code == 1 and "probe server 'echo' does not resolve" in run.err and "4. ok probe" not in run.out, argv
    write_config(tmp_path, {})
    missing_tool = cmcp("--verify", "echo", "nope")
    assert missing_tool.code == 1 and "has no tool 'nope'" in missing_tool.err
    assert executed(log) == []


def test_verify_and_doctor_ignore_an_inherited_config_dir(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = (tmp_path / "elsewhere" / ".claude-parent").resolve()
    parent.mkdir(parents=True)
    (parent / "settings.json").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(parent))  # a parent Claude Code session
    write_config(tmp_path, {"default_profile": "parent"})
    call = cmcp("echo", "whoami")
    assert call.code == 1 and "unknown profile 'parent'" in call.err
    run = cmcp("--verify", "echo", "whoami")
    assert run.code == 1 and "unknown profile 'parent'" in run.err and run.out == ""
    doctor = cmcp("--json", "doctor").json()
    assert "parent" not in next(c for c in doctor["checks"] if c["check"] == "profiles")["detail"]
    write_config(tmp_path, {})
    explicit = cmcp("--verify", "--profile", str(parent), "echo", "whoami")  # an explicit path still works
    assert explicit.code == 0, explicit.err
    assert f"echo/whoami {len(str(parent))} chars" in explicit.out


@pytest.fixture
def work_only(isolated_home: Path, fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> Path:
    """No ~/.claude at all: only ~/.claude-work."""
    monkeypatch.setenv("CMCP_CLAUDE", " ".join(fake_claude))
    work = isolated_home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    return work.resolve()


def test_scoped_resources_need_no_default_profile(work_only: Path) -> None:
    assert cmcp("echo", "whoami").out == str(work_only)
    assert json.loads(cmcp("resources", "echo").out) == [{"uri": "file:///a", "server": "echo"}]
    assert "resource body" in cmcp("resource", "echo", "file:///a").out
    merged = cmcp("--read-only", "--json", "resources")
    assert merged.code == 0, merged.err
    assert {"uri": "file:///a", "server": "echo"} in json.loads(merged.json()["text"])
    assert json.loads(cmcp("builtin", "ListMcpResourcesTool", "server=echo").out)[0]["server"] == "echo"
    assert "server  string" in cmcp("help", "builtin", "ListMcpResourcesTool", tty=True).out  # the known spec


def batch_rows(*rows: dict[str, object], daemon: bool = False, extra: Sequence[str] = ()) -> tuple[int, list[Any]]:
    run = cmcp(*extra, "batch", stdin="\n".join(map(json.dumps, rows)), daemon=daemon)
    return run.code, [json.loads(line) for line in run.out.splitlines()]


def test_a_failing_profile_group_keeps_the_other_group(two_profiles: Path) -> None:
    code, out = batch_rows({"server": "echo-user", "tool": "turnfail"}, {"server": "echo", "tool": "whoami"})
    assert out[1] == {"line": 2, "ok": True, "text": "default", "images": []}
    assert out[0]["ok"] is False and "WorkerError" in out[0]["error"]
    assert code == 1


def test_a_failing_profile_group_keeps_the_other_group_through_the_daemon(two_profiles: Path, daemon_home: Path) -> None:
    _, out = batch_rows({"server": "echo-user", "tool": "turnfail"}, {"server": "echo", "tool": "whoami"}, daemon=True)
    assert out[1]["ok"] is True and out[1]["text"] == "default"
    assert out[0]["ok"] is False and "WorkerError" in out[0]["error"]


def test_image_save_failures_keep_results(home: Path, tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    code, out = batch_rows({"server": "echo", "tool": "echo", "input": {"a": 1}}, {"server": "echo", "tool": "image"},
                           extra=("--save-images", str(blocker)))
    assert code == 4 and len(out) == 2
    assert out[0] == {"line": 1, "ok": True, "text": '{"a": 1}', "images": []}
    assert out[1]["ok"] is True and "could not save images" in out[1]["save_error"]
    assert out[1]["images"] == [{"media_type": "image/png", "bytes": 5, "data": base64.b64encode(b"LOSSY").decode()}]
    direct = cmcp("--save-images", str(blocker), "echo", "image")
    assert direct.code == 4 and "the call ran, but could not save images" in direct.err
    envelope = cmcp("--json", "--save-images", str(blocker), "echo", "image").json()
    assert envelope["ok"] is True and "could not save images" in envelope["save_error"] and envelope["images"][0]["data"]


def test_emit_pyi_skips_server_attributes() -> None:
    specs = [ToolSpec("s", n, "w", "", {}) for n in ("tools", "schema", "call", "_private", "get_page")]
    text = emit_pyi("s", specs)
    cls = next(n for n in ast.parse(text).body if isinstance(n, ast.ClassDef))
    assert [m.name for m in cls.body if isinstance(m, ast.FunctionDef)] == ["get_page"]
    assert "srv[name](...)): _private, call, schema, tools" in text
