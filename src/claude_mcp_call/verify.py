"""Self-test: prove that this Claude Code version makes no real model call through a `Worker`.

1. Trap: a local trap server takes the model API of a normal prompt. The prompt must send its model request
   there; otherwise Claude Code ignores ANTHROPIC_BASE_URL and nothing else here proves anything.
2. Worker: started from an environment that still points ANTHROPIC_BASE_URL at the trap and looks like a
   nested Claude Code session. The trap must get 0 requests, every model request must reach the worker's own
   fake server, `system:init` must say `served_by_anthropic: false`, and the session cost must be 0.
3. /clear: `messages[]` must grow across turns and return to the baseline length after `/clear`, while every
   connected MCP server stays connected.
4. Optional live probe: one real tool call (and the resource listing), with latencies.
"""

import argparse
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .engine import ISOLATION_ENV, MODEL_PATH, Call, ModelWasCalled, ToolFailed, Worker, child_env

__all__ = ["VerifyFailed", "VerifyReport", "main", "verify"]


class VerifyFailed(RuntimeError):
    pass


@dataclass
class VerifyReport:
    checks: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)


class _Trap:
    """A loopback server that records every request and refuses it."""

    def __init__(self) -> None:
        self.hits: list[str] = []
        hits = self.hits

        class Handler(http.server.BaseHTTPRequestHandler):
            def refuse(self) -> None:
                hits.append(f"{self.command} {self.path}")
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = do_HEAD = refuse

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def model_hits(self) -> list[str]:
        return [h for h in self.hits if MODEL_PATH in h]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _check_trap(trap: _Trap, config_dir: Path | None, claude: Sequence[str], say: Callable[[str], None],
                report: VerifyReport) -> None:
    settings = json.dumps({"env": ISOLATION_ENV | {"ANTHROPIC_BASE_URL": trap.url}, "disableAllHooks": True})
    started = time.monotonic()
    prompt = subprocess.Popen([*claude, "-p", "say hi", "--model", "haiku", "--tools", "", "--no-session-persistence",
                               "--setting-sources", "user", "--settings", settings],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env=child_env(trap.url, config_dir))
    try:
        deadline = time.monotonic() + 60
        while not trap.model_hits() and prompt.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        prompt.kill()
        prompt.wait()
    if not trap.model_hits():
        raise VerifyFailed(f"a normal prompt sent no model request to the trap; Claude Code ignores ANTHROPIC_BASE_URL "
                           f"(managed settings?). Requests: {trap.hits}")
    report.timings["trap_seconds"] = time.monotonic() - started
    say(f"1. ok trap: a normal prompt sent its model request to the local trap ({trap.model_hits()[0]}) "
        f"in {report.timings['trap_seconds']:.2f}s")
    trap.hits.clear()


def verify(probe: Call | None = None, *, config_dir: str | os.PathLike[str] | None = None, deny: Sequence[str] = (),
           connect_timeout: float = 30.0, claude: Sequence[str] = ("claude",), say: Callable[[str], None] = print,
           env: Mapping[str, str] | None = None) -> VerifyReport:
    """Run the self-test. Raises VerifyFailed, ModelWasCalled or ToolFailed; returns the passed checks."""
    report = VerifyReport()
    profile = Path(config_dir).expanduser() if config_dir else None

    def ok(line: str) -> None:
        report.checks.append(line)
        say(line)

    trap = _Trap()
    try:
        _check_trap(trap, profile, claude, ok, report)
        # A hostile parent environment: model API on the trap, nested-session markers, an inherited profile.
        base = dict(os.environ if env is None else env) | {
            "ANTHROPIC_BASE_URL": trap.url, "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SSE_PORT": "1", "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude-does-not-exist"),
        }
        started = time.monotonic()
        with Worker(config_dir=profile, deny=deny, connect_timeout=connect_timeout, claude=claude, env=base) as worker:
            report.timings["boot_seconds"] = time.monotonic() - started
            stats = worker.stats()
            if trap.hits:
                raise ModelWasCalled(f"the worker sent requests to the trap: {trap.hits}")
            if worker.served_by_anthropic is not False:
                raise ModelWasCalled(f"system:init served_by_anthropic={worker.served_by_anthropic!r}")
            if not worker.conversation.main_requests:
                raise VerifyFailed("the worker's fake model server received no request")
            connected = sorted(s.name for s in worker.servers() if s.status == "connected")
            ok(f"2. ok worker: served_by_anthropic=false, 0 trap requests, {stats['main_requests']} local model "
               f"requests, boot {report.timings['boot_seconds']:.2f}s, {len(connected)} connected server(s), "
               f"{len(worker.tool_specs())} tool schema(s)")

            worker.clear()
            worker.ping()
            baseline = worker.conversation.message_counts[-1]
            for _ in range(3):
                worker.ping()
            grown = worker.conversation.message_counts[-1]
            if grown <= baseline:
                raise VerifyFailed(f"messages[] did not grow across turns ({baseline} -> {grown})")
            resets = worker.resets
            clear_seconds = worker.clear()
            worker.ping()
            after = worker.conversation.message_counts[-1]
            still = sorted(s.name for s in worker.mcp_status() if s.status == "connected")
            if after != baseline:
                raise VerifyFailed(f"/clear did not reset messages[]: baseline {baseline}, before {grown}, after {after}")
            if worker.resets != resets + 1:
                raise VerifyFailed("/clear produced no conversation_reset event")
            if set(connected) - set(still):
                raise VerifyFailed(f"servers disconnected after /clear: {sorted(set(connected) - set(still))}")
            report.timings["clear_seconds"] = clear_seconds
            ok(f"3. ok /clear: messages[] {baseline} -> {grown} -> {after} in {clear_seconds:.3f}s; "
               f"{len(still)} server(s) still connected, none reconnected")

            if probe is not None:
                started = time.monotonic()
                resources = worker.list_resources()
                report.timings["list_resources_seconds"] = time.monotonic() - started
                started = time.monotonic()
                answer = worker.call_each([probe])[0]
                report.timings["probe_seconds"] = time.monotonic() - started
                if isinstance(answer, ToolFailed):
                    raise answer
                ok(f"4. ok probe: ListMcpResourcesTool {len(resources)} chars in {report.timings['list_resources_seconds']:.2f}s; "
                   f"{probe.server}/{probe.tool} {len(answer)} chars, {len(answer.images)} image(s) in "
                   f"{report.timings['probe_seconds']:.2f}s")
            if trap.hits:
                raise ModelWasCalled(f"the worker sent requests to the trap: {trap.hits}")
            cost = max(worker.costs, default=0.0)
            if cost:
                raise ModelWasCalled(f"Claude Code reported total_cost_usd={cost}")
            ok(f"ok: $0 (total_cost_usd=0 over {worker.turns} turns, 0 trap requests, "
               f"Claude Code {worker.claude_code_version})")
    finally:
        trap.close()
    return report


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="claude-mcp-call", description="Prove that no real model call happens.")
    parser.add_argument("--verify", action="store_true", help="run the self-test (the only mode until the CLI lands)")
    parser.add_argument("server", nargs="?", help="MCP server name for a live probe, as `claude mcp list` shows it")
    parser.add_argument("tool", nargs="?", help="tool name for the live probe")
    parser.add_argument("input", nargs="?", default="{}", help="tool input as JSON (default: {})")
    parser.add_argument("--profile", metavar="DIR", help="Claude Code config folder (CLAUDE_CONFIG_DIR)")
    parser.add_argument("--deny", action="append", default=[], metavar="SERVER", help="turn off this MCP server")
    parser.add_argument("--connect-timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    if bool(args.server) != bool(args.tool):
        parser.error("give both a server and a tool")
    probe = Call(args.server, args.tool, json.loads(args.input)) if args.server else None
    try:
        verify(probe, config_dir=args.profile, deny=args.deny, connect_timeout=args.connect_timeout)
    except (VerifyFailed, ModelWasCalled, ToolFailed) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
