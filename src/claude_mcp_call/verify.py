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
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config, Profile
from .engine import (
    MODEL_PATH,
    BoundedHandler,
    Call,
    LoopbackServer,
    ModelWasCalled,
    ServerInfo,
    ToolFailed,
    Worker,
    WorkerError,
    child_env,
    end_process_group,
    loopback_no_proxy,
    settings_env,
)
from .policy import ReadOnlyPolicy
from .registry import Registry, RegistryError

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
        self.hits: list[tuple[str, str]] = []
        hits = self.hits

        class Handler(BoundedHandler):
            def refuse(self) -> None:
                hits.append((self.command, self.path))
                self.close_connection = True
                self.send_bytes(503, "text/plain", b"")

            do_GET = do_POST = do_HEAD = refuse

        self.server = LoopbackServer(Handler, "cmcp-trap")
        self.url = self.server.url

    def model_hits(self) -> list[str]:
        """Exactly `POST /v1/messages` (any query); token counting and other routes do not count."""
        return [f"{c} {p}" for c, p in self.hits if c == "POST" and urlsplit(p).path == MODEL_PATH]

    def close(self) -> None:
        self.server.close()


def _check_trap(trap: _Trap, config_dir: Path | None, claude: Sequence[str], say: Callable[[str], None],
                report: VerifyReport, *, deny: Sequence[str] = ()) -> None:
    # The same denied servers as the worker: a server the user turned off never starts, not even for the trap.
    settings = json.dumps({"env": settings_env(trap.url, loopback_no_proxy()), "disableAllHooks": True,
                           "deniedMcpServers": [{"serverName": name} for name in dict.fromkeys(deny)]})
    started = time.monotonic()
    # Its own session, so everything it starts (MCP servers, helpers) is one group that ends with it.
    prompt = subprocess.Popen([*claude, "-p", "say hi", "--model", "haiku", "--tools", "", "--no-session-persistence",
                               "--setting-sources", "user", "--settings", settings],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env=child_env(trap.url, config_dir), start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not trap.model_hits() and prompt.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        end_process_group(prompt)
    if not trap.model_hits():
        raise VerifyFailed(f"a normal prompt sent no model request to the trap; Claude Code ignores ANTHROPIC_BASE_URL "
                           f"(managed settings?). Requests: {trap.hits}")
    report.timings["trap_seconds"] = time.monotonic() - started
    say(f"1. ok trap: a normal prompt sent its model request to the local trap ({trap.model_hits()[0]}) "
        f"in {report.timings['trap_seconds']:.2f}s")
    trap.hits.clear()


def _require_zero(worker: Worker, trap: _Trap) -> None:
    """The evidence the worker already enforces per turn, checked again as a whole."""
    if trap.hits:
        raise ModelWasCalled(f"the worker sent requests to the trap: {trap.hits}")
    if worker.served_by_anthropic is not False or not worker.inits_seen:
        raise ModelWasCalled(f"no explicit served_by_anthropic=false (got {worker.served_by_anthropic!r})")
    if worker.inits_seen < worker.results_seen:
        raise ModelWasCalled(f"only {worker.inits_seen} system:init events for {worker.results_seen} results")
    if not worker.results_seen or worker.total_cost_usd != 0:
        raise ModelWasCalled(f"cost evidence missing or non-zero: {worker.results_seen} results, total_cost_usd={worker.total_cost_usd}")
    if not worker.conversation.main_requests:
        raise VerifyFailed("the worker's fake model server received no request")


def probe_server(key: str, infos: Sequence[ServerInfo], config: Config | None = None, profile_dir: Path | None = None) -> str:
    """The exact server name for a probe given as an alias, an advertised slug (collision suffixes included, as
    `cmcp ls` shows them) or a name, resolved by the registry exactly as a client resolves it. A key that resolves
    to nothing usable (an alias whose target is missing, an unknown or unconnected server) raises VerifyFailed:
    it never falls back to a server whose name happens to equal the key."""
    registry = Registry(config)
    registry.add(Profile("verify", profile_dir or (Path.home() / ".claude"), "verify"), infos)
    try:
        return registry.resolve(key).name
    except RegistryError as exc:
        raise VerifyFailed(f"probe server {key!r} does not resolve: {exc}") from None


def verify(probe: Call | None = None, *, config_dir: str | os.PathLike[str] | None = None, deny: Sequence[str] = (),
           connect_timeout: float = 30.0, claude: Sequence[str] = ("claude",), say: Callable[[str], None] = print,
           env: Mapping[str, str] | None = None, config: Config | None = None,
           policy: ReadOnlyPolicy | None = None) -> VerifyReport:
    """Run the self-test. Raises VerifyFailed, ModelWasCalled or ToolFailed; returns the passed checks.

    `deny` adds to the config's `deny`, as a client's does; denied servers start neither for the trap nor for the
    worker. A probe names an MCP server (an alias, slug or name, resolved like a client resolves it) and a tool. With
    an enabled `policy` (`--read-only`) the probe is checked on its resolved server and canonical tool before it
    runs, and the resource listing runs only when the policy permits it for that server."""
    report = VerifyReport()
    policy = policy or ReadOnlyPolicy(enabled=False)
    deny = sorted({*deny, *(config.deny if config else ())})
    if probe is not None:
        if not probe.server or not probe.tool:
            raise VerifyFailed("a probe needs an MCP server and a tool (built-in and resource probes are not supported)")
        target = config.aliases.get(probe.server, probe.server) if config else probe.server
        if probe.server in deny or target in deny:
            raise VerifyFailed(f"probe server {probe.server!r} is turned off by deny ({', '.join(deny)})")
    profile = Path(config_dir).expanduser().resolve() if config_dir else None  # the trap and worker run elsewhere

    def ok(line: str) -> None:
        report.checks.append(line)
        say(line)

    trap = _Trap()
    try:
        _check_trap(trap, profile, claude, ok, report, deny=deny)
        # A hostile parent environment: model API on the trap, nested-session markers, an inherited profile.
        base = dict(os.environ if env is None else env) | {
            "ANTHROPIC_BASE_URL": trap.url, "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SSE_PORT": "1", "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude-does-not-exist"),
        }
        started = time.monotonic()
        with Worker(config_dir=profile, deny=deny, connect_timeout=connect_timeout, claude=claude, env=base,
                    show_hidden=config is not None and config.show_hidden) as worker:
            report.timings["boot_seconds"] = time.monotonic() - started
            stats = worker.stats()
            _require_zero(worker, trap)
            connected = sorted(s.name for s in worker.servers() if s.status == "connected")
            ok(f"2. ok worker: served_by_anthropic=false, 0 trap requests, {stats['main_requests']} local model "
               f"requests, boot {report.timings['boot_seconds']:.2f}s, {len(connected)} connected server(s), "
               f"{len(worker.tool_specs())} tool schema(s)")

            # The baseline is the very first request of this process, before any /clear could have misbehaved.
            pristine = worker.conversation.first_count
            if pristine is None:
                raise VerifyFailed("the worker's fake model server recorded no first request")
            worker.clear()
            worker.ping()
            first = worker.conversation.message_counts[-1]
            for _ in range(3):
                worker.ping()
            grown = worker.conversation.message_counts[-1]
            if grown <= first:
                raise VerifyFailed(f"messages[] did not grow across turns ({first} -> {grown})")
            resets = worker.resets
            clear_seconds = worker.clear()
            worker.ping()  # the worker itself breaks if this request still carries an earlier turn
            after = worker.conversation.message_counts[-1]
            carried = (worker.conversation.markers_for(worker.last_marker) or frozenset()) - {worker.last_marker}
            still = sorted(s.name for s in worker.mcp_status() if s.status == "connected")
            if first != pristine or after != pristine or carried:
                raise VerifyFailed(f"/clear did not reset messages[] to the first request's {pristine}: "
                                   f"{first} after the first clear, {grown} before, {after} after, "
                                   f"{len(carried)} earlier turn(s) carried")
            if worker.resets != resets + 1:
                raise VerifyFailed("/clear produced no conversation_reset event")
            if set(connected) - set(still):
                raise VerifyFailed(f"servers disconnected after /clear: {sorted(set(connected) - set(still))}")
            report.timings["clear_seconds"] = clear_seconds
            ok(f"3. ok /clear: messages[] {pristine} (first request) -> {grown} -> {after} in {clear_seconds:.3f}s, "
               "no earlier turn left in the request; "
               f"all {len(still)} connected server(s) still connected after /clear")

            if probe is not None:
                key = probe.server
                name = probe_server(key, worker.servers(), config, profile)
                spec = worker.schema(name, probe.tool)
                if spec is None:
                    names = ", ".join(s.name for s in worker.tool_specs(name)[:25]) or "none"
                    raise VerifyFailed(f"probe server {name!r} has no tool {probe.tool!r} (tools: {names})")
                tool = spec.name
                if not (verdict := policy.classify(tool, [key, name])):  # the resolved identity, before it runs
                    raise VerifyFailed(f"probe {name}/{tool} is blocked by {policy.source} ({verdict.reason})")
                probe = Call(name, tool, probe.input)
                listing = f"ListMcpResourcesTool skipped (blocked by {policy.source})"
                if policy.classify("ListMcpResourcesTool", [key, name]):
                    started = time.monotonic()
                    resources = worker.list_resources(name if policy.restricts else None)
                    report.timings["list_resources_seconds"] = time.monotonic() - started
                    listing = f"ListMcpResourcesTool {len(resources)} chars in {report.timings['list_resources_seconds']:.2f}s"
                started = time.monotonic()
                answer = worker.call_each([probe])[0]
                report.timings["probe_seconds"] = time.monotonic() - started
                if isinstance(answer, ToolFailed):
                    raise answer
                ok(f"4. ok probe: {listing}; "
                   f"{probe.server}/{probe.tool} {len(answer)} chars, {len(answer.images)} image(s) in "
                   f"{report.timings['probe_seconds']:.2f}s")
            _require_zero(worker, trap)
            ok(f"ok: $0 ({worker.results_seen} results all reported total_cost_usd=0, {worker.inits_seen} system:init "
               f"events all said served_by_anthropic=false, {worker.conversation.main_requests} local model requests, "
               f"0 trap requests, Claude Code {worker.claude_code_version})")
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
    except (VerifyFailed, ModelWasCalled, ToolFailed, WorkerError) as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
