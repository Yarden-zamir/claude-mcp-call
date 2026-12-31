"""The `cmcp` / `claude-mcp-call` command line.

    cmcp ls                                     servers of every profile, with status and fixes
    cmcp tools <server> [--search TEXT]         tools (with --read-only: only the permitted ones)
    cmcp help <server> <tool>                   parameters, types, enums and descriptions
    cmcp <server> <tool> [k=v | k:=json | k=@file | '{json}' | -] ...
    cmcp call <server> <tool> ...               the same, when a server name is also a command
    cmcp builtin <Tool> [args]                  a Claude Code built-in (WebFetch, Read, ...)
    cmcp resources [server] / resource <server> <uri>
    cmcp batch < calls.jsonl                    parallel calls, JSONL in and out
    cmcp mcp [--only a,b] [--http 127.0.0.1:PORT]
    cmcp watch @recipe [k=v] | <name> | <server> <tool> [args]   wait for new records (--follow, --once)
    cmcp emit-pyi <server> / daemon status|stop|restart|refresh / doctor / --verify

Commands are registered with `command(...)`, so another module (`watch`) plugs in the same way. Global options
(`--profile`, `--cwd`, `--chrome`, `--builtin`, `--read-only`, `--json`, `--save-images`, `--no-daemon`, ...) may
appear anywhere on the line.
"""

import argparse
import base64
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from . import system
from .client import Client
from .config import Config, ConfigError, discover_profiles, load_config, resolve_profile
from .daemon import VERSION, DaemonConnection, DaemonError, daemon_env, default_socket_path, discovery_env, stop_daemon
from .engine import RESOURCE_TOOLS, Answer, Call, ModelWasCalled, OfferChanged, ToolFailed, ToolSpec, WorkerError, sanitize_name
from .policy import ReadOnlyPolicy
from .proxy import HttpProxy, Proxy, parse_bind, parse_resource_list, serve_stdio, warm
from .registry import RegistryError, ServerEntry
from .schema import coerce, describe_type, param_order, properties, required
from .stubs import emit_pyi
from .verify import VerifyFailed, verify
from .watch import (
    EXIT_FAILED as WATCH_FAILED,
)
from .watch import (
    EXIT_USAGE as WATCH_USAGE,
)
from .watch import (
    Filters,
    WatchError,
    WatchSpecError,
    build_watch,
    client_context,
    list_recipes,
)
from .watch import (
    run as run_watch,
)

__all__ = ["COMMANDS", "Command", "Context", "UsageError", "command", "main", "parse_tool_args"]

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
EXIT_PARTIAL = 4  # the call ran (do not repeat it), but a local step after it failed: saving images
FAILURES = (ToolFailed, RegistryError, WorkerError, DaemonError, ConfigError, ModelWasCalled, VerifyFailed, OSError)


class UsageError(Exception):
    """A command line that cannot run as written (exit 2)."""


# --- Context and the command registry -------------------------------------------------------------------


@dataclass
class Context:
    """What a command gets: the global options, the streams and a lazily built `Client`."""

    args: argparse.Namespace
    out: IO[str] = field(default_factory=lambda: sys.stdout)
    err: IO[str] = field(default_factory=lambda: sys.stderr)
    stdin: IO[str] = field(default_factory=lambda: sys.stdin)
    _client: Client | None = None
    _config: Config | None = None

    @property
    def tty(self) -> bool:
        try:
            return self.out.isatty()
        except (AttributeError, ValueError):
            return False

    @property
    def json(self) -> bool:
        return bool(self.args.json)

    def builtins(self, extra: Sequence[str] = ()) -> list[str]:
        names = [n.strip() for item in self.args.builtin for n in item.split(",") if n.strip()]
        return list(dict.fromkeys([*names, *(e for e in extra if e not in RESOURCE_TOOLS)]))

    def client(self, *, builtin: Sequence[str] = ()) -> Client:
        if self._client is None:
            a = self.args
            self._client = Client(daemon=not a.no_daemon, profile=a.profile, cwd=a.cwd, chrome=a.chrome,
                                  builtin_tools=self.builtins(builtin), deny=a.deny, mcp_config=a.mcp_config,
                                  timeout=a.call_timeout, connect_timeout=a.connect_timeout, claude=claude_command())
        return self._client

    def config(self) -> Config:
        if self._config is None:
            self._config = load_config()
        return self._config

    def policy(self, enabled: bool | None = None) -> ReadOnlyPolicy:
        on = bool(self.args.read_only) if enabled is None else enabled
        return ReadOnlyPolicy.from_config(self.config(), enabled=on)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def print(self, text: str = "") -> None:
        self.out.write(text + "\n")

    def note(self, text: str) -> None:
        self.err.write(text + "\n")
        self.err.flush()

    def emit_json(self, value: object) -> None:
        self.print(json.dumps(value, indent=2 if self.tty else None, ensure_ascii=False))


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    help: str
    run: Callable[[Context, argparse.Namespace], int]
    configure: Callable[[argparse.ArgumentParser], None] | None = None


COMMANDS: dict[str, Command] = {}


def command(name: str, help: str, configure: Callable[[argparse.ArgumentParser], None] | None = None
            ) -> Callable[[Callable[[Context, argparse.Namespace], int]], Callable[[Context, argparse.Namespace], int]]:
    """Register a subcommand: `@command("watch", "...", configure=add_watch_args)`."""
    def register(run: Callable[[Context, argparse.Namespace], int]) -> Callable[[Context, argparse.Namespace], int]:
        COMMANDS[name] = Command(name, help, run, configure)
        return run
    return register


def claude_command() -> tuple[str, ...]:
    """The `claude` command: `$CMCP_CLAUDE` (shell words) or `claude`."""
    raw = os.environ.get("CMCP_CLAUDE", "").strip()
    return tuple(shlex.split(raw)) if raw else ("claude",)


# --- Arguments: key=value with live JSON-schema coercion -------------------------------------------------


_KEY = re.compile(r"\A([^=:@{\s][^=]*?)(:?)=(.*)\Z", re.DOTALL)


def _read_source(raw: str, stdin: IO[str]) -> str:
    """`@path` -> file text, `@-` -> stdin, `\\@x` -> literal `@x`, anything else unchanged."""
    if raw.startswith("\\@"):
        return raw[1:]
    if not raw.startswith("@"):
        return raw
    path = raw[1:]
    if path == "-":
        return stdin.read()
    try:
        return Path(path).expanduser().read_text()
    except FileNotFoundError:
        raise UsageError(f"no such file: {path} (to pass a literal '@', write \\@{path})") from None
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc}") from None


def _json_object(text: str, where: str) -> dict[str, object]:
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise UsageError(f"{where} is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise UsageError(f"{where} must be a JSON object")
    return value


def parse_tool_args(tokens: Sequence[str], schema: Mapping[str, object] | None = None, stdin: IO[str] | None = None
                    ) -> dict[str, object]:
    """Tool input from command-line tokens, typed by the tool's live JSON schema.

    `key=value` (coerced: `limit=10` is a number when the schema says integer; strings stay strings),
    `key:=json` (raw JSON, no coercion), `key=@file` / `key:=@file.json` / `key=@-` (file or stdin), `\\@` for a
    literal `@`, `'{...}'` (a JSON object) and `-` (a JSON object on stdin). Repeating an array key appends."""
    schema = schema or {}
    props = properties(schema)
    source = stdin if stdin is not None else sys.stdin
    out: dict[str, object] = {}
    explicit: set[str] = set()  # keys given as key=value; they override a JSON object's keys
    tokens = list(tokens)
    if tokens and tokens[0] == "--":
        tokens = tokens[1:]
    for token in tokens:
        if token == "-":
            out.update(_json_object(source.read(), "stdin"))
            continue
        if token.lstrip().startswith("{"):
            out.update(_json_object(token, "the JSON argument"))
            continue
        match = _KEY.match(token)
        if match is None:
            raise UsageError(f"expected key=value, key:=json, key=@file, '{{json}}' or -, got {token!r}")
        key, raw_json, raw = match.group(1), bool(match.group(2)), match.group(3)
        text = _read_source(raw, source)
        prop = props.get(key)
        if prop is None and props and schema.get("additionalProperties") is False:
            raise UsageError(f"unknown parameter {key!r} (parameters: {', '.join(props)})")
        if raw_json:
            try:
                value: object = json.loads(text)
            except ValueError as exc:
                raise UsageError(f"{key}:= needs JSON: {exc}") from None
        else:
            try:
                value = coerce(text, prop or {})
            except ValueError as exc:
                raise UsageError(f"{key}: {exc}") from None
        if key in explicit:
            previous = out[key]
            if not (isinstance(previous, list) and isinstance(value, list) and not raw_json):
                raise UsageError(f"{key} given twice")
            value = [*previous, *value]
        out[key] = value
        explicit.add(key)
    return out


def missing_required(schema: Mapping[str, object], given: Mapping[str, object]) -> list[str]:
    return [name for name in required(schema) if name not in given]


# --- Output -----------------------------------------------------------------------------------------------


def _pretty(text: str) -> str:
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.dumps(json.loads(stripped), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    return text


def save_images(answer: Answer, folder: str | None, stem: str) -> tuple[list[Path], str | None]:
    """Write the answer's images to `folder`: (paths written, None) or, when the folder or a file cannot be written,
    (the paths written before that, the local error). The call itself already ran either way."""
    paths: list[Path] = []
    if not folder or not answer.images:
        return paths, None
    try:
        target = Path(folder).expanduser()
        target.mkdir(parents=True, exist_ok=True)
        base = re.sub(r"[^A-Za-z0-9_.-]+", "-", stem).strip("-") or "image"
        for index, image in enumerate(answer.images, 1):
            ext = mimetypes.guess_extension(image.media_type) or ".bin"
            path = target / f"{base}-{index}{ext}"
            n = 2
            while path.exists():
                path = target / f"{base}-{index}-{n}{ext}"
                n += 1
            path.write_bytes(image.data)
            paths.append(path)
    except OSError as exc:
        return paths, f"could not save images to {folder}: {exc}"
    return paths, None


def _images_json(answer: Answer, saved: Sequence[Path]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for index, image in enumerate(answer.images):
        item: dict[str, object] = {"media_type": image.media_type, "bytes": len(image.data)}
        if index < len(saved):
            item["path"] = str(saved[index])
        else:
            item["data"] = base64.b64encode(image.data).decode()
        out.append(item)
    return out


def render_answer(ctx: Context, answer: Answer, meta: Mapping[str, object]) -> int:
    saved, save_error = save_images(answer, ctx.args.save_images, str(meta.get("tool") or "image"))
    code = EXIT_PARTIAL if save_error else EXIT_OK
    if ctx.json:
        envelope = {"ok": True, "text": str(answer), "images": _images_json(answer, saved), "meta": dict(meta)}
        ctx.emit_json(envelope | ({"save_error": save_error} if save_error else {}))
        return code
    if ctx.tty:
        ctx.print(_pretty(str(answer)).rstrip("\n"))
    else:
        ctx.out.write(str(answer))
        ctx.out.flush()
    for path in saved:
        ctx.note(f"saved image: {path}")
    if save_error:
        ctx.note(f"error: the call ran, but {save_error}")
    elif answer.images and not saved:
        sizes = ", ".join(f"{i.media_type} {len(i.data)} bytes" for i in answer.images)
        ctx.note(f"{len(answer.images)} image(s) not shown ({sizes}); use --save-images DIR or --json")
    return code


def render_failure(ctx: Context, exc: BaseException, meta: Mapping[str, object] | None = None) -> int:
    reason = exc.reason if isinstance(exc, ToolFailed) else str(exc)
    if ctx.json:
        ctx.emit_json({"ok": False, "error": reason, "type": type(exc).__name__, "meta": dict(meta or {})})
    else:
        ctx.note(f"error: {reason}")
    return EXIT_FAIL


def _table(rows: Sequence[Sequence[str]], headers: Sequence[str] | None = None) -> list[str]:
    data = [list(headers)] if headers else []
    data += [list(r) for r in rows]
    if not data:
        return []
    widths = [max(len(r[i]) for r in data) for i in range(len(data[0]) - 1)]
    return ["  ".join([*(c.ljust(w) for c, w in zip(r[:-1], widths, strict=True)), r[-1]]).rstrip() for r in data]


def _summary(text: str, width: int = 90) -> str:
    first = text.strip().split("\n\n", 1)[0].replace("\n", " ")
    first = re.split(r"(?<=[.!?])\s", first, maxsplit=1)[0]
    return first if len(first) <= width else first[: width - 1].rstrip() + "…"


# --- Calls --------------------------------------------------------------------------------------------------


def _call(client: Client, call: Call) -> Answer:
    """A call bound to its exact server name (and a resource tool's exact `server` input) in the profile folder it
    was resolved in: an alias, slug or another profile can never take it over. `OfferChanged` (nothing ran) is
    tried once more, bound the same way."""
    try:
        return client.call(call.server, call.tool, call.input, exact=True, profile=call.profile)
    except OfferChanged:
        return client.call(call.server, call.tool, call.input, exact=True, profile=call.profile)


_STRING = {"type": "string"}
RESOURCE_SPECS: dict[str, ToolSpec] = {
    "ListMcpResourcesTool": ToolSpec("", "ListMcpResourcesTool", "ListMcpResourcesTool",
                                     "List the resources of MCP servers (one server with `server`).",
                                     {"type": "object", "properties": {"server": _STRING}}),
    "ReadMcpResourceTool": ToolSpec("", "ReadMcpResourceTool", "ReadMcpResourceTool", "Read one resource of an MCP server.",
                                    {"type": "object", "properties": {"server": _STRING, "uri": _STRING},
                                     "required": ["server", "uri"]}),
}


class Resolver:
    """Resolves server keys to exact server entries once per command (a batch shares one per key)."""

    def __init__(self, client: Client):
        self.client = client
        self._entries: dict[str, ServerEntry] = {}
        self._builtins: list[ToolSpec] | None = None

    def entry(self, key: str) -> ServerEntry:
        if key not in self._entries:
            self._entries[key] = self.client.resolve(key)
        return self._entries[key]

    def target(self, key: str, tool: str, *, live: bool = False) -> tuple[str, ToolSpec]:
        """(exact server name, canonical spec) of `tool` on server `key`; key `""` is a built-in. The MCP resource
        tools, which Claude Code always offers, use their known spec unless `live`: their call routes by its
        `server` input, so no default-profile worker is needed to look them up."""
        if not key and tool in RESOURCE_SPECS and not live:
            return "", RESOURCE_SPECS[tool]
        if key:
            entry = self.entry(key)
            for spec in entry.tools:
                if spec.name in (tool, sanitize_name(tool)):
                    return entry.name, spec
            names = ", ".join(s.name for s in entry.tools[:25]) or "none"
            raise RegistryError(f"server {entry.name!r} has no tool {tool!r} (tools: {names})")
        if self._builtins is None:
            self._builtins = self.client.tools("")
        for spec in self._builtins:
            if spec.name == tool:
                return "", spec
        raise RegistryError(f"built-in tool {tool!r} is not offered (enable it with --builtin {tool})")

    def authorize(self, policy: ReadOnlyPolicy, key: str, server: str, spec: ToolSpec, input: Mapping[str, object], *,
                  complete: bool = True) -> Call:
        """The exact call to dispatch, after the read-only check on the canonical tool name, the key and the full
        server name, pinned to the profile the key resolved in. A resource tool's `server` input is resolved,
        checked and pinned the same way; in read-only mode it is required, because an unscoped listing would reach
        servers the policy denies. `complete=False` checks only the tool (before its input is known)."""
        verdict = policy.classify(spec.name, [key, server] if server else [])
        if not verdict:
            raise ToolFailed(Call(key, spec.name, dict(input)), f"{spec.name} is blocked by {policy.source} ({verdict.reason})")
        profile = str(self.entry(key).profile.path) if server else None
        if complete and not server and spec.name in RESOURCE_TOOLS:
            target = input.get("server")
            if isinstance(target, str) and target:
                entry = self.entry(target)
                verdict = policy.classify(spec.name, [target, entry.name])
                if not verdict:
                    raise ToolFailed(Call("", spec.name, dict(input)),
                                     f"{spec.name} on {target} is blocked by {policy.source} ({verdict.reason})")
                input = {**input, "server": entry.name}
                profile = str(entry.profile.path)
            elif policy.restricts:
                raise ToolFailed(Call("", spec.name, dict(input)),
                                 f"{spec.name} needs a server input (server=<name>) in read-only mode, so the policy can "
                                 "check that server; `cmcp --read-only resources` lists server by server")
        return Call(server, spec.name, dict(input), profile)


def run_call(ctx: Context, server: str, tool: str, tokens: Sequence[str]) -> int:
    meta: dict[str, object] = {"server": server, "tool": tool}
    try:
        resolver = Resolver(ctx.client(builtin=() if server else (tool,)))
        name, spec = resolver.target(server, tool)
        meta["server"] = name or server
        policy = ctx.policy()
        resolver.authorize(policy, server, name, spec, {}, complete=False)  # refuse a blocked tool before reading input
        input = parse_tool_args(tokens, spec.input_schema, ctx.stdin)
        missing = missing_required(spec.input_schema, input)
        if missing:
            hint = f"cmcp help {server} {tool}" if server else f"cmcp help builtin {tool}"
            raise UsageError(f"missing required parameter(s): {', '.join(missing)} (see `{hint}`)")
        call = resolver.authorize(policy, server, name, spec, input)
        started = time.monotonic()
        answer = _call(resolver.client, call)
        meta["seconds"] = round(time.monotonic() - started, 3)
    except UsageError:
        raise
    except FAILURES as exc:
        return render_failure(ctx, exc, meta)
    return render_answer(ctx, answer, meta)


def _call_each(client: Client, calls: Sequence[Call]) -> list[Answer | ToolFailed]:
    """Bound calls in parallel; a request that fails as a whole (a lost daemon) fails each of these calls."""
    try:
        return client.call_each(calls, exact=True)
    except FAILURES as exc:
        return [ToolFailed(c, f"{type(exc).__name__}: {exc}") for c in calls]


def _resource_call(ctx: Context, tool: str, key: str | None, input: Mapping[str, object]) -> Call:
    """A resource tool call for server `key` (None: every server), resolved and checked like a tool call."""
    resolver = Resolver(ctx.client())
    _, spec = resolver.target("", tool)
    return resolver.authorize(ctx.policy(), "", "", spec, {**input, **({"server": key} if key else {})})


# --- Commands -------------------------------------------------------------------------------------------------


def _ls_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--all", action="store_true", help="(default) every server of every profile")


@command("ls", "servers of every profile: slug, status, profile, tools and the fix for a broken one", _ls_args)
def cmd_ls(ctx: Context, ns: argparse.Namespace) -> int:
    entries = ctx.client().servers()
    rows = [{"slug": e.slug, "name": e.name, "profile": e.profile.name, "status": e.status, "source": e.info.source,
             "tools": len(e.tools), "diagnostic": e.diagnostic} for e in entries]
    if ctx.json:
        ctx.emit_json(rows)
        return EXIT_OK
    if not ctx.tty:
        for r in rows:
            ctx.print("\t".join(str(r[k]) for k in ("slug", "status", "profile", "tools", "name")))
        return EXIT_OK
    ctx.print("\n".join(_table([[str(r[k]) for k in ("slug", "status", "profile", "tools", "name")] for r in rows],
                               ["SERVER", "STATUS", "PROFILE", "TOOLS", "NAME"])))
    problems = [str(r["diagnostic"]) for r in rows if r["diagnostic"]]
    if problems:
        ctx.print()
        for line in problems:
            ctx.print(f"! {line}")
    try:
        aliases = ctx.config().aliases
    except ConfigError as exc:
        ctx.note(f"warning: {exc}")
        aliases = {}
    if aliases:
        ctx.print()
        ctx.print("aliases: " + ", ".join(f"{k} -> {v}" for k, v in sorted(aliases.items())))
    return EXIT_OK


def _tool_signature(spec: ToolSpec) -> str:
    """Compact `tool(req: type, opt?: type)` signature for 1-call schema discovery."""
    props = properties(spec.input_schema)
    req, opt = param_order(spec.input_schema)
    req_set = set(req)
    parts = [f"{name}{'' if name in req_set else '?'}: {describe_type(props.get(name, {}))}" for name in (*req, *opt)]
    return f"{spec.name}({', '.join(parts)})"


def _tools_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server", help="alias, slug or name (`builtin` for the enabled built-ins)")
    p.add_argument("--search", metavar="TEXT", help="only tools whose name or description contains TEXT")
    p.add_argument("--params", action="store_true", help="include compact parameter signatures (req: type, opt?: type)")


@command("tools", "a server's tools (with --read-only: exactly the ones read-only mode permits)", _tools_args)
def cmd_tools(ctx: Context, ns: argparse.Namespace) -> int:
    server = "" if ns.server == "builtin" else ns.server
    specs = ctx.client().tools(server)
    if ns.search:
        needle = ns.search.lower()
        specs = [s for s in specs if needle in s.name.lower() or needle in s.description.lower()]
    policy = ctx.policy()
    verdicts = {s.name: policy.classify(s.name, [server, s.server] if server else []) for s in specs}
    shown = [s for s in specs if verdicts[s.name]]
    blocked = [s.name for s in specs if not verdicts[s.name]]
    if ctx.json:
        ctx.emit_json([{"name": s.name, "server": s.server, "wire_name": s.wire_name, "description": s.description,
                        "input_schema": dict(s.input_schema), "read_only": s.read_only,
                        **({"read_only_verdict": verdicts[s.name].reason} if policy.covers([server, s.server]) else {})} for s in shown])
        return EXIT_OK
    if not ctx.tty:
        for s in shown:
            head = _tool_signature(s) if ns.params else s.name
            ctx.print(f"{head}\t{_summary(s.description, 200)}")
        return EXIT_OK
    width = shutil.get_terminal_size((120, 20)).columns
    if ns.params:
        for s in shown:
            ctx.print(_tool_signature(s))
            summary = _summary(s.description, max(20, width - 3))
            if summary:
                ctx.print(f"  {summary}")
    else:
        names = max((len(s.name) for s in shown), default=0)
        for s in shown:
            ctx.print(f"{s.name.ljust(names)}  {_summary(s.description, max(20, width - names - 3))}")
    if blocked:
        ctx.note(f"\n{len(blocked)} tool(s) blocked by {policy.source}: {', '.join(blocked)}")
    if not shown:
        ctx.note("no tools" + (f" matching {ns.search!r}" if ns.search else ""))
    return EXIT_OK


def _help_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server", nargs="?", help="alias, slug or name (`builtin` for built-ins)")
    p.add_argument("tool", nargs="?")


@command("help", "a tool's parameters: types, required, enums, defaults and descriptions", _help_args)
def cmd_help(ctx: Context, ns: argparse.Namespace) -> int:
    if not ns.server or not ns.tool:
        ctx.print(overview())
        return EXIT_OK if not ns.server else EXIT_USAGE
    server = "" if ns.server == "builtin" else ns.server
    resolver = Resolver(ctx.client(builtin=() if server else (ns.tool,)))
    try:
        full, spec = resolver.target(server, ns.tool, live=True)
    except FAILURES:
        if server or ns.tool not in RESOURCE_SPECS:
            raise
        full, spec = resolver.target(server, ns.tool)  # no default profile to ask: the known spec
    names = [server, full] if server else []
    verdict = ctx.policy(enabled=True).classify(spec.name, names)
    always = ctx.policy(enabled=False).covers(names)
    schema = spec.input_schema
    if ctx.json:
        ctx.emit_json({"name": spec.name, "server": spec.server, "wire_name": spec.wire_name, "description": spec.description,
                       "input_schema": dict(schema), "read_only": spec.read_only,
                       "read_only_mode": {"allowed": verdict.allowed, "reason": verdict.reason, "always": always}})
        return EXIT_OK
    props = properties(schema)
    req, opt = param_order(schema)
    ctx.print(f"{spec.name}  ({spec.server or 'built-in'})")
    if spec.description.strip():
        ctx.print()
        ctx.print(spec.description.strip())
    ctx.print()
    if props or req:
        ctx.print("Parameters:")
        rows = []
        for name in [*req, *opt]:
            prop = props.get(name, {})
            extra = []
            if "default" in prop:
                extra.append(f"default {json.dumps(prop['default'])}")
            description = " ".join(str(prop.get("description") or "").split())
            rows.append([f"  {name}", describe_type(prop), "required" if name in req else "optional",
                         "; ".join([*extra, description]) if extra else description])
        ctx.print("\n".join(_table(rows)))
    else:
        ctx.print("Parameters: none")
    ctx.print()
    ctx.print(f"Read-only mode{' (always on for this server)' if always else ''}: {'allowed' if verdict else 'blocked'} ({verdict.reason})")
    example = " ".join(f"{n}=..." for n in req)
    ctx.print(f"Example: cmcp {shlex.quote(ns.server)} {shlex.quote(spec.name)} {example}".rstrip())
    return EXIT_OK


def _resources_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server", nargs="?", help="one server (default: every server)")


@command("resources", "MCP resources of one server or of all", _resources_args)
def cmd_resources(ctx: Context, ns: argparse.Namespace) -> int:
    client = ctx.client()
    if ns.server or not ctx.policy().restricts:
        answer = _call(client, _resource_call(ctx, "ListMcpResourcesTool", ns.server, {}))
    else:
        # Read-only: list server by server, so a server whose resource listing is denied stays out.
        merged: list[object] = []
        for key in dict.fromkeys(e.slug for e in client.servers() if e.status == "connected"):
            try:
                call = _resource_call(ctx, "ListMcpResourcesTool", key, {})
            except ToolFailed as exc:
                ctx.note(f"skipped: {exc.reason}")
                continue
            try:
                part = json.loads(_call(client, call))
            except ValueError:
                continue
            merged.extend(part if isinstance(part, list) else [])
        answer = Answer(json.dumps(merged) if merged else "No resources found.")
    items = parse_resource_list(answer)
    if ctx.json:
        ctx.emit_json({"ok": True, "resources": items, "text": str(answer)})
        return EXIT_OK
    if not ctx.tty:
        ctx.out.write(str(answer))
        return EXIT_OK
    if not items:
        ctx.print(str(answer).strip() or "no resources")
        return EXIT_OK
    try:
        raw = json.loads(answer)
    except ValueError:
        raw = []
    servers = {str(r.get("uri")): str(r.get("server") or "") for r in raw if isinstance(r, dict)} if isinstance(raw, list) else {}
    ctx.print("\n".join(_table([[str(i["uri"]), str(i.get("name", "")), servers.get(str(i["uri"]), "")] for i in items],
                               ["URI", "NAME", "SERVER"])))
    return EXIT_OK


def _resource_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server")
    p.add_argument("uri")


@command("resource", "read one MCP resource", _resource_args)
def cmd_resource(ctx: Context, ns: argparse.Namespace) -> int:
    meta = {"server": ns.server, "uri": ns.uri, "tool": "ReadMcpResourceTool"}
    try:
        answer = _call(ctx.client(), _resource_call(ctx, "ReadMcpResourceTool", ns.server, {"uri": ns.uri}))
    except FAILURES as exc:
        return render_failure(ctx, exc, meta)
    return render_answer(ctx, answer, meta)


def _call_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server")
    p.add_argument("tool")
    p.add_argument("input", nargs=argparse.REMAINDER, help="k=v, k:=json, k=@file, '{json}' or -")


@command("call", "call a tool (the explicit form of `cmcp <server> <tool> ...`)", _call_args)
def cmd_call(ctx: Context, ns: argparse.Namespace) -> int:
    return run_call(ctx, ns.server, ns.tool, ns.input)


def _builtin_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("tool", help="WebFetch, Read, Grep, ... (enabled for this call)")
    p.add_argument("input", nargs=argparse.REMAINDER)


@command("builtin", "call a Claude Code built-in tool (WebFetch echoes the page markdown at $0)", _builtin_args)
def cmd_builtin(ctx: Context, ns: argparse.Namespace) -> int:
    return run_call(ctx, "", ns.tool, ns.input)


def _batch_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("file", nargs="?", default="-", help="JSONL file (default: stdin)")


def _batch_line(line: str, index: int) -> tuple[Call | None, object, str | None]:
    try:
        raw = json.loads(line)
    except ValueError as exc:
        return None, None, f"line {index + 1}: invalid JSON: {exc}"
    if not isinstance(raw, dict):
        return None, None, f"line {index + 1}: expected a JSON object"
    rid = raw.get("id")
    server, tool = raw.get("server") or "", raw.get("tool")
    input = raw.get("input", raw.get("arguments", {}))
    if not isinstance(server, str) or not isinstance(tool, str) or not tool:
        return None, rid, f"line {index + 1}: needs \"tool\" (and \"server\", empty for a built-in)"
    if not isinstance(input, dict):
        return None, rid, f"line {index + 1}: \"input\" must be an object"
    return Call(server, tool, input), rid, None


@command("batch", "parallel calls: one {\"server\",\"tool\",\"input\",\"id\"} per line in, one result per line out", _batch_args)
def cmd_batch(ctx: Context, ns: argparse.Namespace) -> int:
    text = ctx.stdin.read() if ns.file == "-" else Path(ns.file).read_text()
    lines = [(i, line) for i, line in enumerate(text.splitlines()) if line.strip()]
    parsed = [(i, *_batch_line(line, i)) for i, line in lines]
    builtins = [c.tool for _, c, _, _ in parsed if c is not None and not c.server]
    client = ctx.client(builtin=builtins)
    policy = ctx.policy()
    resolver = Resolver(client)
    runnable: list[tuple[int, Call]] = []
    results: dict[int, dict[str, object]] = {}
    for i, raw_call, rid, error in parsed:
        base: dict[str, object] = {"line": i + 1} | ({"id": rid} if rid is not None else {})
        if raw_call is None:
            results[i] = {**base, "ok": False, "error": error, "type": "UsageError"}
            continue
        # The same resolution and read-only check as a direct call: canonical tool name, key and full server name.
        try:
            server, spec = resolver.target(raw_call.server, raw_call.tool)
            call = resolver.authorize(policy, raw_call.server, server, spec, raw_call.input)
        except FAILURES as exc:
            reason = exc.reason if isinstance(exc, ToolFailed) else str(exc)
            results[i] = {**base, "ok": False, "error": reason, "type": type(exc).__name__}
            continue
        results[i] = base
        runnable.append((i, call))
    if runnable:
        outcomes = _call_each(client, [c for _, c in runnable])
        retry = [n for n, o in enumerate(outcomes) if isinstance(o, OfferChanged)]  # nothing ran: once more
        if retry:
            # Only the retried rows take the retry's outcome (or its failure); finished rows keep theirs, so a caller
            # never repeats a write that already ran.
            for n, outcome in zip(retry, _call_each(client, [runnable[n][1] for n in retry]), strict=True):
                outcomes[n] = outcome
        for (i, call), outcome in zip(runnable, outcomes, strict=True):
            if isinstance(outcome, ToolFailed):
                results[i] |= {"ok": False, "error": outcome.reason, "type": type(outcome).__name__}
            else:
                saved, save_error = save_images(outcome, ctx.args.save_images, call.tool)
                results[i] |= {"ok": True, "text": str(outcome), "images": _images_json(outcome, saved)}
                if save_error:  # the call ran: the row stays ok; images not saved come back inline
                    results[i]["save_error"] = save_error
    failed = partial = 0
    for i, _ in lines:
        failed += not results[i].get("ok")
        partial += "save_error" in results[i]
        ctx.print(json.dumps(results[i], ensure_ascii=False))
    return EXIT_FAIL if failed else EXIT_PARTIAL if partial else EXIT_OK


def _mcp_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--only", action="append", default=None, metavar="SERVERS",
                   help="comma-separated servers to expose (default: every connected server)")
    p.add_argument("--http", metavar="HOST:PORT", help="serve Streamable HTTP on a loopback address instead of stdio")
    p.add_argument("--token", metavar="TOKEN", default=os.environ.get("CMCP_MCP_TOKEN"),
                   help="HTTP only: require `Authorization: Bearer TOKEN` (default: $CMCP_MCP_TOKEN)")


@command("mcp", "serve the tools as a standard MCP server (stdio, or loopback HTTP)", _mcp_args)
def cmd_mcp(ctx: Context, ns: argparse.Namespace) -> int:
    only = None if ns.only is None else [k.strip() for item in ns.only for k in item.split(",") if k.strip()]
    if only is not None and not only:  # an explicit filter that names nothing must never widen to every server
        raise UsageError("--only names no server; give server keys (cmcp ls) or leave --only out")
    bind = parse_bind(ns.http) if ns.http else None  # refuse a non-loopback address before anything starts
    proxy = Proxy(ctx.client(), only=only, builtins=ctx.builtins(), policy=ctx.policy())
    warm(proxy)
    if bind is None:
        serve_stdio(proxy)
        return EXIT_OK
    server = HttpProxy(proxy, *bind, token=ns.token)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    server.start()
    ctx.note(f"cmcp mcp: serving MCP (Streamable HTTP) at {server.url}" + (" (bearer token required)" if ns.token else ""))
    try:
        stop.wait()
    finally:
        server.close()
    return EXIT_OK


def _pyi_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("server")
    p.add_argument("-o", "--output", metavar="FILE", help="write the stub to FILE (default: stdout)")


@command("emit-pyi", "a typed Protocol stub (.pyi) of a server's tools, for IDE and ty autocomplete", _pyi_args)
def cmd_emit_pyi(ctx: Context, ns: argparse.Namespace) -> int:
    specs = ctx.client().tools(ns.server)
    text = emit_pyi(ns.server, specs)
    if ns.output:
        Path(ns.output).write_text(text)
        ctx.note(f"wrote {ns.output} ({len(specs)} tools)")
    else:
        ctx.out.write(text)
    return EXIT_OK


def _daemon_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("action", choices=["status", "stop", "restart", "refresh"])


def _daemon_request(method: str, *, autostart: bool = False) -> object:
    conn = DaemonConnection(default_socket_path(), autostart=autostart)
    try:
        return conn.request(method, {}, idempotent=method in ("status", "hello"))
    finally:
        conn.close()


@command("daemon", "the shared daemon: status, stop, restart or refresh (after `claude mcp login`)", _daemon_args)
def cmd_daemon(ctx: Context, ns: argparse.Namespace) -> int:
    path = default_socket_path()
    result: object
    if ns.action == "stop":
        stopped = stop_daemon(path)
        result = {"stopped": stopped, "running": False}
        message = "stopped" if stopped else "not running"
    elif ns.action == "restart":
        stop_daemon(path)
        _daemon_request("hello", autostart=True)
        result = _daemon_request("status")
        message = None
    else:
        try:
            result = _daemon_request(ns.action)
        except (DaemonError, OSError):
            result = {"running": False}
            if ctx.json:
                ctx.emit_json(result)
            else:
                ctx.note(f"daemon: not running ({path})")
            return EXIT_FAIL if ns.action == "status" else EXIT_OK
        message = None
    if isinstance(result, dict) and ns.action != "stop":
        result = {"running": True, **result}
    if ctx.json or (message is None and not ctx.tty):
        ctx.emit_json(result)
    else:
        ctx.print(message or _daemon_summary(result))
    return EXIT_OK


def _daemon_summary(result: object) -> str:
    if not isinstance(result, dict):
        return json.dumps(result)
    if "generation" in result and "pid" not in result:
        return f"refreshed: generation {result['generation']}, {result.get('retired_pools', 0)} pool(s) retired"
    pools = result.get("pools") if isinstance(result.get("pools"), list) else []
    lines = [f"daemon pid {result.get('pid')} (v{result.get('version')}), socket {result.get('socket')}",
             f"uptime {result.get('uptime')} s, {result.get('workers')} worker(s), {result.get('connections')} connection(s), "
             f"{result.get('requests')} request(s)"]
    for pool in pools or []:
        if isinstance(pool, dict):
            lines.append(f"  pool {pool.get('profile')}: {json.dumps({k: v for k, v in pool.items() if k != 'profile'})}")
    negative = result.get("negative_cache")
    if isinstance(negative, list) and negative:
        lines.append(f"  denied (dead servers): {', '.join(str(n.get('server')) for n in negative if isinstance(n, dict))}")
    return "\n".join(lines)


@command("doctor", "check Python, Claude Code, config, profiles, the daemon and every server")
def cmd_doctor(ctx: Context, ns: argparse.Namespace) -> int:
    checks: list[dict[str, object]] = []

    def check(name: str, ok: bool, detail: str, *, fatal: bool = True) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "fatal": fatal})

    check("python", sys.version_info >= (3, 15), sys.version.split()[0])
    claude = claude_command()
    found = shutil.which(claude[0])
    if found:
        try:
            # The daemon's scrubbed environment: no nested-session variables, inherited profile or proxy token.
            done = subprocess.run(system.resolve_program([*claude, "--version"]), check=False, capture_output=True, text=True, timeout=20,
                                  stdin=subprocess.DEVNULL, env=daemon_env())
            ok = done.returncode == 0
            detail = done.stdout.strip() if ok else f"`{claude[0]} --version` exited {done.returncode}: {done.stderr.strip()[:300]}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, detail = False, f"could not run `{claude[0]} --version`: {exc}"
        check("claude", ok, f"{found} {detail}".strip())
    else:
        check("claude", False, f"{claude[0]!r} is not on PATH; install Claude Code and log in")
    config: Config | None = None
    try:
        config = ctx.config()
        check("config", True, str(config.path) + ("" if config.path and config.path.exists() else " (not present; defaults)"))
    except ConfigError as exc:
        check("config", False, str(exc))
    try:
        profiles = discover_profiles(config, discovery_env())  # as the daemon sees them: no inherited CLAUDE_CONFIG_DIR
        check("profiles", bool(profiles), ", ".join(f"{p.name} ({p.path})" for p in profiles) or "none found (~/.claude)")
        if ctx.args.profile:
            chosen = resolve_profile(ctx.args.profile, profiles, config)
            check("profile", True, f"{chosen.name} ({chosen.path})")
    except ConfigError as exc:
        check("profiles", False, str(exc))
    try:
        status = _daemon_request("status")
        detail = (f"pid {status.get('pid')}, {status.get('workers')} worker(s)" if isinstance(status, dict) else "running")
        check("daemon", True, detail, fatal=False)
    except (DaemonError, OSError):
        check("daemon", True, "not running (starts on first use)", fatal=False)
    entries: list[ServerEntry] = []
    if found and all(c["ok"] for c in checks if c["fatal"]):
        started = time.monotonic()
        try:
            entries = ctx.client().servers()
            connected = sum(e.status == "connected" for e in entries)
            check("servers", bool(entries), f"{connected} of {len(entries)} connected in {time.monotonic() - started:.2f}s")
        except FAILURES as exc:
            check("servers", False, f"{type(exc).__name__}: {exc}")
    problems = [e for e in entries if e.diagnostic]
    for entry in problems:
        check(f"server {entry.slug}", False, str(entry.diagnostic), fatal=False)
    if ctx.json:
        ctx.emit_json({"ok": all(c["ok"] for c in checks if c["fatal"]), "checks": checks,
                       "servers": [{"slug": e.slug, "name": e.name, "profile": e.profile.name, "status": e.status,
                                    "tools": len(e.tools), "diagnostic": e.diagnostic} for e in entries]})
    else:
        for c in checks:
            mark = "ok  " if c["ok"] else ("FAIL" if c["fatal"] else "warn")
            ctx.print(f"{mark}  {c['check']}: {c['detail']}")
        if entries:
            ctx.print()
            ctx.print("\n".join(_table([[e.slug, e.status, e.profile.name, str(len(e.tools)), e.name] for e in entries],
                                       ["SERVER", "STATUS", "PROFILE", "TOOLS", "NAME"])))
    return EXIT_OK if all(c["ok"] for c in checks if c["fatal"]) else EXIT_FAIL


# --- watch ------------------------------------------------------------------------------------------------------

WATCH_EPILOG = """\\
forms:
  cmcp watch @RECIPE [param=value ...]          a recipe (~/.config/claude-mcp-call/recipes, $CMCP_RECIPES_PATH, examples)
  cmcp watch --recipe FILE [@name] [param=value]
  cmcp watch NAME [param=value ...]             a named watch from config.json ("watches")
  cmcp watch SERVER TOOL [key=value ...]        any tool, ad hoc (input typed by its schema)
  cmcp watch --resource SERVER URI              an MCP resource
  cmcp watch --list                             recipes and named watches

modes: wait (default: the first batch as a JSON array, exit 0; --timeout exits 3), --follow (one NDJSON batch per
line, state in $XDG_STATE_HOME/claude-mcp-call/watches/NAME.json), --once (one poll against --state; prints [] when
nothing changed; --exit-nonzero-on-changes exits 5 on changes). A source failing --max-failures times in a row exits 1.

examples (recipes: cmcp watch --list; the repository ships examples/recipes):
  cmcp watch @chat-thread url=https://chat.example.com/archives/C123/p1796220616163369 --timeout 2h
  cmcp watch @chat-channel channel=C123 --contains outage --follow --exec 'notify-send "$(cat)"'
  cmcp watch tracker search_issues query='assignee = me' --items data.issues --id key --fp fields.updated --edits
  cmcp watch --resource docs file:///status.md --format text --contains done
  cmcp watch radar --once --exit-nonzero-on-changes
"""


def _watch_args(p: argparse.ArgumentParser) -> None:
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog = WATCH_EPILOG
    p.add_argument("target", nargs="*", help="@recipe | NAME | SERVER TOOL, then key=value parameters or tool input")
    p.add_argument("--recipe", metavar="FILE", help="a recipe file (pick one of several with @name)")
    p.add_argument("--resource", action="store_true", help="SERVER URI: watch an MCP resource")
    p.add_argument("--list", action="store_true", help="list recipes and named watches")
    r = p.add_argument_group("records (ad-hoc watches; recipes declare their own)")
    r.add_argument("--format", choices=["auto", "json", "ndjson", "blocks", "text"], help="answer format (default: auto)")
    r.add_argument("--items", metavar="PATH", help="dotted path to the array of records (json)")
    r.add_argument("--unwrap", metavar="PATH", action="append", default=[], help="JSON path whose string is the real text")
    r.add_argument("--split", metavar="REGEX", help="blocks: regex between records")
    r.add_argument("--pattern", metavar="REGEX", help="blocks: regex with named groups per record")
    r.add_argument("--field", action="append", default=[], metavar="NAME=PATH|REGEX", help="add a field (repeatable)")
    r.add_argument("--id", metavar="FIELD|TEMPLATE", help="record identity (default: its `id`, else the whole record)")
    r.add_argument("--fp", "--fingerprint", dest="fp", metavar="FIELDS|TEMPLATE",
                   help="comma-separated fields (or a template) whose change is an edit (default: the whole record)")
    r.add_argument("--cursor", metavar="FIELD|TEMPLATE", help="a growing value (time, sequence) for {{cursor}} and --since")
    r.add_argument("--parser-cmd", metavar="CMD", help="shell filter: the raw answer on stdin, records text on stdout")
    f = p.add_argument_group("filters (all must pass)")
    f.add_argument("--where", action="append", default=[], metavar="EXPR", help="field=value, field!=v, field>N, field~re, ...")
    f.add_argument("--contains", action="append", default=[], metavar="TEXT", help="text contains any of these (no case)")
    f.add_argument("--regex", action="append", default=[], metavar="RE", help="text matches any of these")
    f.add_argument("--include-self", action="store_true", help="drop the recipe's not-self filter (loop risk)")
    f.add_argument("--edits", action="store_true", help="also report records whose fingerprint changed")
    f.add_argument("--initial", action="store_true", help="also report what is there at the first poll")
    m = p.add_argument_group("run")
    m.add_argument("--follow", action="store_true", help="run until stopped, one NDJSON batch per line")
    m.add_argument("--once", action="store_true", help="poll once against the saved state")
    m.add_argument("--exit-nonzero-on-changes", action="store_true", help="--once: exit 5 when something changed")
    m.add_argument("--state", metavar="FILE", help="state file (default: watches/NAME.json, or NAME-HASH.json for a recipe or ad hoc)")
    m.add_argument("--name", metavar="NAME", help="name of an ad-hoc watch (state file and payloads)")
    m.add_argument("--since", metavar="WHEN", help="report records after this (2h, an epoch, an ISO time); default: now")
    m.add_argument("--interval", metavar="S", help="seconds between polls (default: the recipe's, else 10)")
    m.add_argument("--timeout", metavar="DUR", help="stop after this (90s, 15m, 2h); wait mode exits 3")
    m.add_argument("--max-failures", type=int, metavar="N", help="exit 1 after N failed polls in a row (default 3)")
    m.add_argument("--coalesce-ttl", type=float, metavar="S", help="share identical reads for S seconds (default 3)")
    a = p.add_argument_group("actions")
    a.add_argument("--exec", metavar="CMD", help="run CMD per batch with the batch JSON on stdin")
    a.add_argument("--webhook", metavar="URL", help="POST each batch (retried on failure)")
    a.add_argument("--webhook-secret", metavar="SECRET", default=os.environ.get("CMCP_WEBHOOK_SECRET"),
                   help="sign: X-Watch-Signature: sha256=<HMAC>; ${VAR} expands (default: $CMCP_WEBHOOK_SECRET)")
    a.add_argument("--cooldown", metavar="S", help="--follow: minimum seconds between action runs (default 0)")
    a.add_argument("--max-text", type=int, metavar="N", help="cut a record's text to N characters (default 4000)")


def _template(value: str | None, *, join: bool = False) -> str | None:
    """`key` -> `{{key}}`; `a,b` -> `{{a}}|{{b}}` (with join); a template stays as it is."""
    if not value:
        return None
    if "{{" in value:
        return value
    parts = [v.strip() for v in value.split(",")] if join else [value.strip()]
    return "|".join(f"{{{{{p}}}}}" for p in parts if p)


def _is_param(token: str) -> bool:
    return _KEY.match(token) is not None or token.lstrip().startswith("{") or token == "-"


def _adhoc_spec(ctx: Context, ns: argparse.Namespace, server: str, tool: str, tokens: Sequence[str]) -> dict[str, object]:
    extract: dict[str, object] = {}
    if ns.format:
        extract["format"] = ns.format
    for key in ("items", "split", "pattern"):
        if getattr(ns, key):
            extract[key] = getattr(ns, key)
    if ns.unwrap:
        extract["unwrap"] = ns.unwrap
    fields: dict[str, str] = {}
    for item in ns.field:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise UsageError(f"--field needs NAME=PATH or NAME=REGEX, got {item!r}")
        fields[name] = value
    if fields:
        extract["fields"] = fields
    spec: dict[str, object] = {"name": ns.name or f"{server or 'resource'}-{tool}".replace(" ", "-"), "extract": extract}
    if ns.resource:
        spec["resource"] = {"server": server, "uri": tool}
    else:
        resolver = Resolver(ctx.client(builtin=() if server else (tool,)))
        name, tspec = resolver.target(server, tool)
        input = parse_tool_args(tokens, tspec.input_schema, ctx.stdin)
        missing = missing_required(tspec.input_schema, input)
        if missing:
            raise UsageError(f"missing required parameter(s): {', '.join(missing)} (see `cmcp help {server} {tool}`)")
        spec |= {"server": server, "tool": tspec.name, "input": input}
    for key, value in (("id", _template(ns.id)), ("fingerprint", _template(ns.fp, join=True)),
                       ("cursor", _template(ns.cursor)), ("parser_cmd", ns.parser_cmd)):
        if value:
            spec[key] = value
    return spec


def _watch_overrides(ns: argparse.Namespace) -> dict[str, object]:
    out: dict[str, object] = {}
    for key in ("follow", "once", "include_self", "exit_nonzero_on_changes"):
        if getattr(ns, key):
            out[key] = True
    for key in ("interval", "timeout", "max_failures", "state", "since", "exec", "webhook", "webhook_secret",
                "cooldown", "max_text"):
        value = getattr(ns, key)
        if value is not None and value != "":
            out[key] = value
    return out


def _watch_list(ctx: Context) -> int:
    recipes = list_recipes()
    try:
        watches = sorted(ctx.config().raw_watches)
    except ConfigError as exc:
        ctx.note(f"warning: {exc}")
        watches = []
    rows = [{"kind": "recipe", "name": f"@{n}", "description": str(r.get("description") or ""), "file": str(path)}
            for n, (path, r) in sorted(recipes.items())]
    rows += [{"kind": "watch", "name": n, "description": "", "file": str(ctx.config().path)} for n in watches]
    if ctx.json or not ctx.tty:
        ctx.emit_json(rows)
    else:
        ctx.print("\\n".join(_table([[r["name"], r["description"]] for r in rows], ["NAME", "DESCRIPTION"])))
    return EXIT_OK


@command("watch", "wait for new or changed records of any tool, resource, recipe or named watch ($0, no model)", _watch_args)
def cmd_watch(ctx: Context, ns: argparse.Namespace) -> int:
    if ns.list:
        return _watch_list(ctx)
    target = list(ns.target)
    filters = Filters(ns.where, ns.contains, ns.regex, True if ns.edits else None, True if ns.initial else None)
    overrides = _watch_overrides(ns)
    routing = client_context(ctx.client())  # profile, cwd, chrome, ...: part of the watch identity and event ids
    try:
        if ns.recipe or (target and target[0].startswith("@")):
            recipe = target.pop(0) if target and target[0].startswith("@") else None
            params = parse_tool_args(target, None, ctx.stdin)
            built = build_watch(recipe=recipe, recipe_file=ns.recipe, params=params, overrides=overrides, filters=filters, context=routing)
        elif ns.resource:
            if len(target) != 2:
                raise UsageError("--resource takes SERVER URI")
            built = build_watch(spec=_adhoc_spec(ctx, ns, target[0], target[1], []), overrides=overrides, filters=filters, context=routing)
        elif len(target) == 1 or (len(target) > 1 and _is_param(target[1])):
            params = parse_tool_args(target[1:], None, ctx.stdin)
            built = build_watch(name=target[0], params=params, config=ctx.config(), overrides=overrides, filters=filters, context=routing)
        elif len(target) >= 2:
            built = build_watch(spec=_adhoc_spec(ctx, ns, target[0], target[1], target[2:]), overrides=overrides, filters=filters,
                                context=routing)
        else:
            raise UsageError("nothing to watch: cmcp watch @recipe | NAME | SERVER TOOL (see cmcp watch --help, --list)")
        return run_watch(built, client=ctx.client(), out=ctx.out, err=ctx.err, pretty=ctx.tty,
                         policy=ReadOnlyPolicy.from_config(ctx.config()), strict=bool(ctx.args.read_only),
                         coalesce_ttl=ns.coalesce_ttl)
    except WatchSpecError as exc:
        ctx.note(f"usage error: {exc}")
        return WATCH_USAGE
    except WatchError as exc:
        ctx.note(f"error: {exc}")
        return WATCH_FAILED


# --- Entry point ------------------------------------------------------------------------------------------------


def global_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cmcp", add_help=False, allow_abbrev=False)
    g = p.add_argument_group("global options (anywhere on the line)")
    g.add_argument("--profile", metavar="NAME|DIR", help="Claude Code profile name or CLAUDE_CONFIG_DIR (default: route per server)")
    g.add_argument("--cwd", metavar="DIR", help="also load this project's settings and .mcp.json")
    g.add_argument("--chrome", action="store_true", help="add Claude in Chrome (server `chrome`)")
    g.add_argument("--builtin", action="append", default=[], metavar="TOOLS", help="enable Claude Code built-ins (comma-separated)")
    g.add_argument("--deny", action="append", default=[], metavar="SERVER", help="turn a server off")
    g.add_argument("--mcp-config", action="append", default=[], metavar="FILE", help="extra MCP config file")
    g.add_argument("--read-only", action="store_true", help="only tools the fail-closed read-only classifier permits")
    g.add_argument("--json", action="store_true", help="structured output ({ok, text, images, meta})")
    g.add_argument("--save-images", metavar="DIR", help="write returned images to DIR")
    g.add_argument("--no-daemon", action="store_true", help="run workers in this process instead of the shared daemon")
    g.add_argument("--call-timeout", type=float, default=120.0, metavar="S", help="per-call timeout (default 120)")
    g.add_argument("--connect-timeout", type=float, default=30.0, metavar="S", help="MCP connect timeout (default 30)")
    g.add_argument("--verify", action="store_true", help="prove that no real model call happens: --verify [server tool [json]]")
    g.add_argument("--version", action="store_true", help="print the version")
    return p


def overview() -> str:
    width = max(len(n) for n in COMMANDS)
    commands = "\n".join(f"  {name.ljust(width)}  {c.help}" for name, c in COMMANDS.items())
    options = global_parser().format_help().split("\n", 2)[-1]
    return textwrap.dedent("""\
        usage: cmcp [options] <command> ...
               cmcp [options] <server> <tool> [key=value | key:=json | key=@file | '{json}' | -] ...

        Call MCP tools, resources and claude.ai connectors through Claude Code, with no model call.

        commands:
        """) + commands + "\n\n" + options.strip() + "\n"


def run_verify(ctx: Context, rest: Sequence[str]) -> int:
    if len(rest) not in (0, 2, 3):
        raise UsageError("--verify takes nothing, or a server and a tool (and a JSON input)")
    probe = Call(rest[0], rest[1], _json_object(rest[2], "the probe input") if len(rest) == 3 else {}) if rest else None
    if probe is not None and not probe.server:
        raise UsageError("--verify needs an MCP server for its probe (built-in and resource probes are not supported)")
    try:
        config = ctx.config()
        # The client's profile choice: --profile, else the configured default_profile, else ~/.claude.
        config_dir = None
        if ctx.args.profile or config.default_profile:
            config_dir = resolve_profile(ctx.args.profile, discover_profiles(config, discovery_env()), config).config_dir
        verify(probe, config_dir=config_dir, deny=ctx.args.deny, connect_timeout=ctx.args.connect_timeout,
               claude=claude_command(), say=ctx.print, config=config, policy=ctx.policy())
    except FAILURES as exc:
        ctx.note(f"FAILED: {exc}")
        return EXIT_FAIL
    return EXIT_OK


def main(argv: Sequence[str] | None = None, *, stdout: IO[str] | None = None, stderr: IO[str] | None = None,
         stdin: IO[str] | None = None) -> int:
    """Run the CLI; returns the exit code (0 ok, 1 failed, 2 usage, 130 interrupted)."""
    args, rest = global_parser().parse_known_args(list(sys.argv[1:] if argv is None else argv))
    ctx = Context(args, stdout or sys.stdout, stderr or sys.stderr, stdin or sys.stdin)
    try:
        if args.version:
            ctx.print(f"claude-mcp-call {VERSION}")
            return EXIT_OK
        if args.verify:
            return run_verify(ctx, rest)
        if not rest or rest[0] in ("-h", "--help"):
            ctx.print(overview())
            return EXIT_OK
        name = rest[0]
        if name in COMMANDS:
            spec = COMMANDS[name]
            parser = argparse.ArgumentParser(prog=f"cmcp {name}", description=spec.help, allow_abbrev=False)
            if spec.configure:
                spec.configure(parser)
            try:
                ns = parser.parse_args(rest[1:])
            except SystemExit as exc:
                return int(exc.code or 0)
            return spec.run(ctx, ns)
        if name.startswith("-"):
            raise UsageError(f"unknown option {name!r} (see cmcp --help)")
        if len(rest) < 2:
            raise UsageError(f"{name!r} is not a command; to call a tool: cmcp {name} <tool> [args] (tools: cmcp tools {name})")
        return run_call(ctx, rest[0], rest[1], rest[2:])
    except UsageError as exc:
        ctx.note(f"usage error: {exc}")
        return EXIT_USAGE
    except FAILURES as exc:
        return render_failure(ctx, exc)
    except ValueError as exc:  # parse_bind and other argument errors
        ctx.note(f"error: {exc}")
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return EXIT_OK
    finally:
        ctx.close()
