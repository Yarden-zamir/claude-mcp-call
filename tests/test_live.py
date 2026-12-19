"""Live end-to-end checks against the real, logged-in Claude Code. Run with `CMCP_LIVE=1 uv run pytest -m live`.

They need a connected server; `CMCP_LIVE_SERVER` (default `slack`), `CMCP_LIVE_READ_TOOL` (a read-only tool that
takes no required input, default `slack_read_user_profile`) and `CMCP_LIVE_WRITE_TOOL` (a write tool that read-only
mode must hide, default `slack_send_message`) pick them. Each run uses its own daemon in a temporary cache folder.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = [pytest.mark.live, pytest.mark.skipif(os.environ.get("CMCP_LIVE") != "1", reason="set CMCP_LIVE=1")]

REAL_ENV = dict(os.environ)  # captured before the isolation fixtures replace HOME and the cache folder
SERVER = REAL_ENV.get("CMCP_LIVE_SERVER", "slack")
READ_TOOL = REAL_ENV.get("CMCP_LIVE_READ_TOOL", "slack_read_user_profile")
WRITE_TOOL = REAL_ENV.get("CMCP_LIVE_WRITE_TOOL", "slack_send_message")
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def live_env() -> Iterator[dict[str, str]]:
    cache = Path(tempfile.mkdtemp(prefix="cmcp-live"))
    env = {k: v for k, v in REAL_ENV.items() if k != "CMCP_CLAUDE"} | {"XDG_CACHE_HOME": str(cache)}
    try:
        yield env
    finally:
        subprocess.run(["uv", "run", "cmcp", "daemon", "stop"], cwd=ROOT, env=env, capture_output=True, timeout=60, check=False)
        shutil.rmtree(cache, ignore_errors=True)


def cmcp(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["uv", "run", "cmcp", *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180, check=False)


def test_live_mcp_proxy_read_only(live_env: dict[str, str]) -> None:
    proc = subprocess.Popen(["uv", "run", "cmcp", "mcp", "--only", SERVER, "--read-only"], cwd=ROOT, env=live_env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdin is not None and proc.stdout is not None
    ids = iter(range(1, 100))

    def request(method: str, params: dict[str, object]) -> dict:
        rid = next(ids)
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        reply = json.loads(proc.stdout.readline())
        assert reply["id"] == rid, reply
        return reply

    try:
        started = time.monotonic()
        init = request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "live", "version": "1"}})
        assert init["result"]["serverInfo"]["name"] == "claude-mcp-call"
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()
        tools = {t["name"]: t for t in request("tools/list", {})["result"]["tools"]}
        listed = time.monotonic() - started
        assert READ_TOOL in tools and WRITE_TOOL not in tools, sorted(tools)
        assert all("__" not in name for name in tools)  # one server: unprefixed names
        assert tools[READ_TOOL]["inputSchema"]["type"] == "object"
        started = time.monotonic()
        result = request("tools/call", {"name": READ_TOOL, "arguments": {}})["result"]
        called = time.monotonic() - started
        assert result["isError"] is False and result["content"][0]["type"] == "text" and result["content"][0]["text"].strip()
        blocked = request("tools/call", {"name": WRITE_TOOL, "arguments": {"channel_id": "x", "message": "never sent"}})
        assert blocked["error"]["code"] == -32602 and "blocked by --read-only" in blocked["error"]["message"]
        print(f"\nlive proxy: {len(tools)} read-only tools listed in {listed:.2f}s (cold), {READ_TOOL} in {called:.2f}s")
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=60) == 0


def test_live_cli(live_env: dict[str, str]) -> None:
    ls = cmcp(live_env, "--json", "ls")
    assert ls.returncode == 0, ls.stderr
    assert any(r["slug"] == SERVER and r["status"] == "connected" for r in json.loads(ls.stdout))
    tools = cmcp(live_env, "tools", SERVER, "--read-only")
    names = [line.split("\t")[0] for line in tools.stdout.splitlines()]
    assert tools.returncode == 0 and READ_TOOL in names and WRITE_TOOL not in names
    help_ = cmcp(live_env, "help", SERVER, READ_TOOL)
    assert help_.returncode == 0 and READ_TOOL in help_.stdout and "Read-only mode: allowed" in help_.stdout
    call = cmcp(live_env, "--json", "--read-only", SERVER, READ_TOOL)
    assert call.returncode == 0, call.stderr
    assert json.loads(call.stdout)["ok"] is True
    doctor = cmcp(live_env, "doctor")
    assert doctor.returncode == 0, doctor.stdout + doctor.stderr
