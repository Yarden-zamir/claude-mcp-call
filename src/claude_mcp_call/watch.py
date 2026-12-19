"""The generic watch engine: poll any MCP tool or resource through Claude Code at $0 and report only what changed.

A watch is one or more *sources*. A source is pure data (a JSON object, from the command line, a recipe file or the
config), never code that knows a server:

    {
      "params":  {"url": {"regex": "archives/(?P<channel>[^/]+)/p(?P<a>\\d{10})(?P<b>\\d{6})"}},
      "setup":   [{"as": "me", "server": "chat", "tool": "read_profile", "extract": {"fields": {"uid": "ID: (\\w+)"}}}],
      "poll":    {"server": "chat", "tool": "read_thread", "input": {"channel": "{{params.channel}}", "oldest": "{{cursor}}"}},
      "extract": {"format": "blocks", "split": "\\n(?=--- )", "fields": {"ts": "TS: ([\\d.]+)", "text": "> (.*)"}},
      "id": "{{ts}}", "cursor": "{{ts}}", "floor": "{{epoch}}", "fingerprint": "{{text}}",
      "not_self": ["author != {{setup.me.uid}}"],
      "fanout": {"when": ["replies > 0"], "trigger": "{{replies}}", "server": "chat", "tool": "read_thread", ...}
    }

Each poll runs every source's calls in one parallel `call_each` per stage (setup, poll, fanout, pagination), turns
answers into records (`extract.py`), and diffs records by `id` and `fingerprint` against the state. The first poll of
a stream is the baseline (nothing fires) unless the source has a `floor` and the record a `cursor` at or before it.
Records that pass the filters become `Event`s.

Modes (see `run`): wait (block until the first batch, exit 0), follow (NDJSON batches until stopped, state kept in
`$XDG_STATE_HOME/claude-mcp-call/watches/<name>.json`), once (one poll against the saved state). Actions: `--exec`
(batch JSON on stdin) and signed `--webhook` (HMAC-SHA256 `X-Watch-Signature`, retried).
"""

import contextlib
import dataclasses
import hashlib
import hmac
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Protocol

from .config import Config, ConfigError, expand, load_config
from .engine import Answer, Call, ToolFailed
from .extract import (
    ExtractError,
    Scope,
    Where,
    contains_any,
    extract,
    fingerprint,
    lookup,
    matches,
    parse_where,
    regex_any,
    render,
    render_text,
    to_number,
    to_text,
)
from .policy import ReadOnlyPolicy

__all__ = [
    "EXIT_CHANGES",
    "EXIT_FAILED",
    "EXIT_OK",
    "EXIT_TIMEOUT",
    "EXIT_USAGE",
    "Event",
    "Filters",
    "Options",
    "WatchError",
    "WatchSpecError",
    "Watcher",
    "batch_payload",
    "build_watch",
    "find_recipe",
    "list_recipes",
    "load_recipe_file",
    "recipe_dirs",
    "run",
    "sign",
    "state_path",
    "watch",
]

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_TIMEOUT, EXIT_CHANGES = 0, 1, 2, 3, 5
DEFAULT_INTERVAL = 10.0
DEFAULT_COALESCE_TTL = 3.0
DEFAULT_ID = "{{id or (record | json)}}"  # a record's own `id`, else the whole record
MAX_SEEN = 5000
RATE_LIMIT_MARKERS = ("ratelimit", "rate_limit", "rate limit", "rate-limit", "too many requests", "429")
RATE_LIMIT_WAIT, RATE_LIMIT_MAX_WAIT = 60.0, 300.0
EXEC_TIMEOUT = 60.0
PARSER_TIMEOUT = 30.0
WEBHOOK_TIMEOUT = 20.0
WEBHOOK_ATTEMPTS = 3
SOURCE_KEYS = frozenset({
    "name", "description", "interval", "params", "setup", "poll", "extract", "id", "cursor", "fingerprint", "floor",
    "where", "contains", "regex", "not_self", "contains_field", "edits", "initial", "fanout", "emit", "seen_as",
    "parser_cmd", "server", "tool", "input", "resource", "profile", "coalesce_ttl", "paginate", "foreach", "recipe",
})
LIST_KEYS = frozenset({"where", "contains", "regex", "not_self"})
WATCH_OPTION_KEYS = frozenset({
    "follow", "once", "include_self", "exec", "webhook", "webhook_secret", "cooldown", "timeout", "max_failures",
    "state", "since", "max_text", "exit_nonzero_on_changes", "sources",
})


class WatchError(RuntimeError):
    """The watch cannot go on: a source keeps failing, cannot be resolved, or setup found nothing."""


class WatchSpecError(WatchError):
    """A recipe, source spec or parameter is invalid (a usage error: exit 2)."""


class CallClient(Protocol):
    """What the watch needs from `Client`."""

    def call_each(self, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False
                  ) -> list[Answer | ToolFailed]: ...


def log_to(stream: IO[str] | None) -> Callable[[str], None]:
    def say(message: str) -> None:
        if stream is not None:
            stream.write(f"[cmcp watch {datetime.now():%H:%M:%S}] {message}\n")
            stream.flush()
    return say


# --- Events ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event:
    """One new or edited record. `event["field"]` reads the record; `to_json()` is the flat form printed and sent
    (`event_id`, `change`, `watch`, `source` first; a record field of the same name is shadowed)."""

    event_id: str
    change: str  # "new" or "edited"
    watch: str
    source: str
    id: str
    record: Mapping[str, object]

    def __getitem__(self, key: str) -> object:
        return self.to_json()[key]

    def get(self, key: str, default: object = None) -> object:
        return self.to_json().get(key, default)

    def to_json(self) -> dict[str, object]:
        return {**self.record, "event_id": self.event_id, "change": self.change, "watch": self.watch,
                "source": self.source, "key": self.id}


def event_id(source: str, rid: str, change: str, fp: str = "") -> str:
    """Deterministic: the same record and change always gives the same id (receivers can dedupe across restarts)."""
    raw = "\0".join([source, rid, change, fp if change == "edited" else ""])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def batch_payload(events: Sequence[Event], watch: str = "") -> dict[str, object]:
    ids = sorted(e.event_id for e in events)
    return {"event_id": hashlib.sha256("\n".join(ids).encode()).hexdigest()[:24], "watch": watch, "count": len(events),
            "events": [e.to_json() for e in events]}


# --- Recipes --------------------------------------------------------------------------------------------------


def recipe_dirs(env: Mapping[str, str] | None = None) -> list[Path]:
    """Where `@name` looks: `$CMCP_RECIPES_PATH` (os.pathsep-separated), `~/.config/claude-mcp-call/recipes`, then
    the repository's `examples/recipes` when running from a checkout."""
    source = os.environ if env is None else env
    dirs = [Path(p).expanduser() for p in source.get("CMCP_RECIPES_PATH", "").split(os.pathsep) if p]
    base = Path(source["XDG_CONFIG_HOME"]) if source.get("XDG_CONFIG_HOME") else Path(source.get("HOME") or Path.home()) / ".config"
    dirs.append(base / "claude-mcp-call" / "recipes")
    checkout = Path(__file__).resolve().parents[2] / "examples" / "recipes"
    if checkout.is_dir():
        dirs.append(checkout)
    return dirs


def load_recipe_file(path: Path) -> dict[str, dict[str, object]]:
    """A recipe file: one recipe (an object with `name`, or named after the file) or `{"recipes": {name: recipe}}`."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise WatchSpecError(f"no such recipe file: {path}") from None
    except (OSError, ValueError) as exc:
        raise WatchSpecError(f"{path}: cannot read recipe: {exc}") from None
    if not isinstance(data, dict):
        raise WatchSpecError(f"{path}: a recipe file must be a JSON object")
    if isinstance(data.get("recipes"), dict):
        out: dict[str, dict[str, object]] = {}
        for name, recipe in data["recipes"].items():
            if not isinstance(recipe, dict):
                raise WatchSpecError(f"{path}: recipes.{name} must be an object")
            out[str(name)] = {**recipe, "name": recipe.get("name", name)}
        return out
    name = str(data.get("name") or path.stem)
    return {name: {**data, "name": name}}


def list_recipes(extra: Sequence[Path] = (), env: Mapping[str, str] | None = None) -> dict[str, tuple[Path, dict[str, object]]]:
    """Every recipe by name; earlier directories win (your own recipes shadow the examples)."""
    found: dict[str, tuple[Path, dict[str, object]]] = {}
    for folder in [*extra, *recipe_dirs(env)]:
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            if path.name.endswith(".example.json") or path.name.startswith("."):
                continue
            try:
                recipes = load_recipe_file(path)
            except WatchSpecError:
                continue
            for name, recipe in recipes.items():
                found.setdefault(name, (path, recipe))
    return found


def find_recipe(name: str, path: str | os.PathLike[str] | None = None, env: Mapping[str, str] | None = None) -> dict[str, object]:
    """`@name` (searching `recipe_dirs`), or a recipe from an explicit file (`name` picks one of several)."""
    name = name.removeprefix("@")
    if path is not None:
        recipes = load_recipe_file(Path(path).expanduser())
        if name:
            if name not in recipes:
                raise WatchSpecError(f"{path} has no recipe {name!r} (recipes: {', '.join(sorted(recipes))})")
            return recipes[name]
        if len(recipes) != 1:
            raise WatchSpecError(f"{path} has several recipes; pick one with @name ({', '.join(sorted(recipes))})")
        return next(iter(recipes.values()))
    known = list_recipes(env=env)
    if name not in known:
        where = ", ".join(str(d) for d in recipe_dirs(env))
        raise WatchSpecError(f"no recipe named {name!r} (known: {', '.join(sorted(known)) or 'none'}; looked in {where})")
    return known[name][1]


# --- Specs ------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class CallSpec:
    """A templated call: a tool (`server` + `tool`), a built-in (`server` "") or a resource (`resource` URI)."""

    server: str
    tool: str
    input: Mapping[str, object]
    resource: str | None = None
    profile: str | None = None
    coalesce_ttl: float | None = None
    paginate: Mapping[str, object] | None = None
    parser_cmd: str | None = None

    @classmethod
    def parse(cls, raw: Mapping[str, object], where: str) -> CallSpec:
        resource = raw.get("resource")
        server = raw.get("server", "")
        if isinstance(resource, dict):
            server, resource = resource.get("server", server), resource.get("uri")
        tool = raw.get("tool") or ("ReadMcpResourceTool" if resource else "")
        if not isinstance(server, str) or not isinstance(tool, str) or not tool:
            raise WatchSpecError(f"{where} needs \"server\" and \"tool\" (or \"resource\": {{\"server\", \"uri\"}})")
        if resource is not None and (not isinstance(resource, str) or not server):
            raise WatchSpecError(f"{where}.resource needs a server and a URI")
        input = raw.get("input", {})
        if not isinstance(input, dict):
            raise WatchSpecError(f"{where}.input must be an object")
        ttl = raw.get("coalesce_ttl")
        paginate = raw.get("paginate")
        if paginate is not None and (not isinstance(paginate, dict) or not paginate.get("param")
                                     or not (paginate.get("cursor_path") or paginate.get("cursor_regex"))):
            raise WatchSpecError(f"{where}.paginate needs \"param\" and \"cursor_path\" or \"cursor_regex\"")
        profile = raw.get("profile")
        parser_cmd = raw.get("parser_cmd")
        return cls(server, tool, dict(input), resource if isinstance(resource, str) else None,
                   str(profile) if profile else None, float(ttl) if isinstance(ttl, (int, float)) else None,
                   dict(paginate) if isinstance(paginate, dict) else None, str(parser_cmd) if parser_cmd else None)


def _render_input(template: Mapping[str, object], scope: Scope) -> dict[str, object]:
    """Fill the input; a value that renders to null or "" is left out (an empty `{{cursor}}` means no cursor)."""
    out: dict[str, object] = {}
    for key, value in template.items():
        rendered = render(value, scope)
        if rendered is None or rendered == "":
            continue
        out[key] = rendered
    return out


def _wheres(raw: object, where: str) -> list[Where]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise WatchSpecError(f"{where} must be a filter string or a list of them")
    try:
        return [parse_where(i) for i in items]
    except ExtractError as exc:
        raise WatchSpecError(f"{where}: {exc}") from None


def _string_list(raw: object, where: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and all(isinstance(i, str) for i in raw):
        return list(raw)
    raise WatchSpecError(f"{where} must be a string or a list of strings")


@dataclass(slots=True)
class SetupSpec:
    name: str
    call: CallSpec
    extract: Mapping[str, object]
    many: bool
    required: bool
    refresh_every: float | None


@dataclass(slots=True)
class FanoutSpec:
    call: CallSpec
    when: list[Where]
    trigger: str
    extract: Mapping[str, object]
    id: str | None
    cursor: str | None
    fingerprint: str | None
    emit: Mapping[str, object]
    max: int
    prime: bool


@dataclass(frozen=True, slots=True)
class Filters:
    """Filters and switches from the command line or the Python call, added to every source of a watch."""

    where: Sequence[str] = ()
    contains: Sequence[str] = ()
    regex: Sequence[str] = ()
    edits: bool | None = None
    initial: bool | None = None
    parser: Callable[[str], object] | None = None


@dataclass(slots=True)
class Source:
    """One compiled source of a watch."""

    name: str
    params: dict[str, object]
    setup: list[SetupSpec]
    poll: CallSpec
    foreach: list[str]
    foreach_key: str
    foreach_max: int
    extract: Mapping[str, object]
    id: str
    cursor: str | None
    fingerprint: str | None
    floor: str | None
    where: list[Where]
    not_self: list[Where]
    contains: list[str]
    regex: list[re.Pattern[str]]
    contains_field: str
    edits: bool
    initial: bool
    fanout: FanoutSpec | None
    emit: Mapping[str, object]
    seen_as: str
    interval: float | None
    parser: Callable[[str], object] | None = None


def _bind_params(declared: object, given: Mapping[str, object], where: str) -> tuple[dict[str, object], list[Where]]:
    """Check and expand parameters: defaults, required ones, `regex` named groups (added as params) and the filters
    a given parameter turns on (`"where"`)."""
    if declared is None:
        declared = {}
    if not isinstance(declared, dict):
        raise WatchSpecError(f"{where}.params must be an object")
    unknown = sorted(set(given) - set(declared))
    if unknown:
        names = ", ".join(sorted(declared)) or "none"
        raise WatchSpecError(f"unknown parameter(s) {', '.join(unknown)} for {where} (parameters: {names})")
    params: dict[str, object] = {}
    wheres: list[Where] = []
    derived: dict[str, object] = {}  # named groups of a parameter's regex; an explicit parameter wins over them
    for name, raw in declared.items():
        spec = raw if isinstance(raw, dict) else {"default": raw}
        value = given.get(name, spec.get("default"))
        if value is None or value == "":
            params[name] = ""
            continue
        params[name] = value
        pattern = spec.get("regex")
        if pattern:
            match = re.search(str(pattern), to_text(value))
            if match is None:
                raise WatchSpecError(f"parameter {name}={to_text(value)!r} does not match {pattern!r}")
            derived.update({k: v for k, v in match.groupdict().items() if v})
        wheres += _wheres(spec.get("where"), f"{where}.params.{name}.where")
    for key, value in derived.items():
        if params.get(key, "") == "":
            params[key] = value
    for name, raw in declared.items():
        spec = raw if isinstance(raw, dict) else {}
        if spec.get("regex"):  # groups a regex did not set still exist (empty), so templates can test them
            for group in re.compile(str(spec["regex"])).groupindex:
                params.setdefault(group, "")
        if spec.get("required") and params.get(name, "") == "":
            hint = f" ({spec['description']})" if spec.get("description") else ""
            raise WatchSpecError(f"{where} needs parameter {name}=...{hint}")
    return params, wheres


def compile_source(name: str, spec: Mapping[str, object], params: Mapping[str, object] | None = None,
                   filters: Filters | None = None) -> Source:
    """Check and compile one source spec with its parameters. Raises WatchSpecError."""
    flt = filters or Filters()
    unknown = sorted(set(spec) - SOURCE_KEYS - WATCH_OPTION_KEYS)
    if unknown:
        raise WatchSpecError(f"source {name!r}: unknown keys {', '.join(unknown)}")
    bound, param_wheres = _bind_params(spec.get("params"), params or {}, f"source {name!r}")
    poll_raw = spec.get("poll")
    if poll_raw is None:  # ad-hoc form: the call keys at the top level
        poll_raw = {k: spec[k] for k in ("server", "tool", "input", "resource", "profile", "coalesce_ttl", "paginate",
                                          "parser_cmd", "foreach") if k in spec}
    elif "parser_cmd" in spec and isinstance(poll_raw, dict):
        poll_raw = {**poll_raw, "parser_cmd": spec["parser_cmd"]}
    if not isinstance(poll_raw, dict):
        raise WatchSpecError(f"source {name!r}: poll must be an object")
    poll = CallSpec.parse(poll_raw, f"source {name!r} poll")
    foreach = _string_list(poll_raw.get("foreach"), f"source {name!r} poll.foreach")
    setups: list[SetupSpec] = []
    raw_setup = spec.get("setup") or []
    if not isinstance(raw_setup, list):
        raise WatchSpecError(f"source {name!r}: setup must be a list")
    for i, step in enumerate(raw_setup):
        if not isinstance(step, dict) or not isinstance(step.get("as"), str):
            raise WatchSpecError(f"source {name!r}: setup[{i}] needs \"as\" (the name its result goes by)")
        refresh = step.get("refresh_every")
        setups.append(SetupSpec(str(step["as"]), CallSpec.parse(step, f"source {name!r} setup {step['as']}"),
                                _mapping(step.get("extract"), "setup.extract"), bool(step.get("many", False)),
                                bool(step.get("required", True)),
                                float(refresh) if isinstance(refresh, (int, float)) and refresh > 0 else None))
    fan = spec.get("fanout")
    fanout: FanoutSpec | None = None
    if fan is not None:
        if not isinstance(fan, dict):
            raise WatchSpecError(f"source {name!r}: fanout must be an object")
        fanout = FanoutSpec(CallSpec.parse(fan, f"source {name!r} fanout"), _wheres(fan.get("when"), "fanout.when"),
                            str(fan.get("trigger") or "{{record | json}}"),
                            _mapping(fan.get("extract") or spec.get("extract"), "fanout.extract"),
                            _opt_str(fan.get("id")), _opt_str(fan.get("cursor")), _opt_str(fan.get("fingerprint")),
                            _mapping(fan.get("emit"), "fanout.emit"), _int(fan.get("max"), 20), bool(fan.get("prime", False)))
    try:
        patterns = [re.compile(r) for r in [*_string_list(spec.get("regex"), "regex"), *flt.regex]]
    except re.error as exc:
        raise WatchSpecError(f"source {name!r}: bad --regex: {exc}") from None
    extract_spec = _mapping(spec.get("extract"), f"source {name!r}: extract")
    interval = spec.get("interval")
    text_format = extract_spec.get("format") == "text"
    return Source(
        name=name, params=bound, setup=setups, poll=poll, foreach=foreach,
        foreach_key=str(poll_raw.get("key") or "{{item | json}}"), foreach_max=_int(poll_raw.get("max"), 50),
        extract=extract_spec, id=str(spec.get("id") or ("output" if text_format else DEFAULT_ID)),
        cursor=_opt_str(spec.get("cursor")), fingerprint=_opt_str(spec.get("fingerprint")), floor=_floor(spec.get("floor")),
        where=[*_wheres(spec.get("where"), "where"), *param_wheres, *_wheres(list(flt.where), "--where")],
        not_self=_wheres(spec.get("not_self"), "not_self"),
        contains=[*_string_list(spec.get("contains"), "contains"), *flt.contains], regex=patterns,
        contains_field=str(spec.get("contains_field", "text")),
        edits=text_format or bool(flt.edits) or bool(spec.get("edits", False)),
        initial=bool(spec.get("initial", False)) if flt.initial is None else flt.initial,
        fanout=fanout, emit=_mapping(spec.get("emit"), "emit"), seen_as=str(spec.get("seen_as") or name),
        interval=float(interval) if isinstance(interval, (int, float)) else None, parser=flt.parser,
    )


def _int(value: object, default: int) -> int:
    number = to_number(value)
    return int(number) if number is not None else default


def _mapping(value: object, where: str) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise WatchSpecError(f"{where} must be an object")
    return {str(k): v for k, v in value.items()}


def _opt_str(value: object) -> str | None:
    return str(value) if value not in (None, "") else None


def _floor(value: object) -> str | None:
    if value is True:
        return "{{epoch}}"
    return _opt_str(value) if value is not False else None


# --- State ------------------------------------------------------------------------------------------------------


def state_dir(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    base = Path(source["XDG_STATE_HOME"]) if source.get("XDG_STATE_HOME") else Path.home() / ".local" / "state"
    return base / "claude-mcp-call" / "watches"


def state_path(name: str, env: Mapping[str, str] | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.@-]+", "-", name).strip("-.") or "watch"
    return state_dir(env) / f"{safe}.json"


def write_atomic(path: Path, data: object) -> None:
    """Write JSON so a reader (or a crash) never sees half a file: a private temp file, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@dataclass(slots=True)
class _Runtime:
    """Per-source state that is not saved: setup results, failure counts and the next due time."""

    setup: dict[str, object] = field(default_factory=dict)
    setup_at: dict[str, float] = field(default_factory=dict)
    failures: int = 0
    rate_limits: int = 0
    due: float = 0.0
    polls: int = 0


# --- The watcher -------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class _Plan:
    """One call to run in a stage, and what its answer is for."""

    source: Source
    spec: CallSpec
    call: Call
    exact: bool
    ttl: float
    stream: str = "main"
    scope: Scope | None = None
    setup: SetupSpec | None = None
    parent: str = ""
    baseline: bool = False


class Watcher:
    """Polls sources and returns events. Use it as a context manager (it closes a client it created).

    `client` is a `Client` (or anything with `call_each`); `policy` is applied before any call: a tool the read-only
    classifier blocks for a write or action word never runs from a watch (allow it with `read_only.allow`), and with
    `strict` every tool must be permitted by read-only mode."""

    def __init__(self, sources: Sequence[Source], *, name: str = "watch", client: CallClient | None = None,
                 max_failures: int = 3, since: float | None = None, max_text: int = 4000, include_self: bool = False,
                 policy: ReadOnlyPolicy | None = None, strict: bool = False, say: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.time, coalesce_ttl: float | None = None):
        if not sources:
            raise WatchSpecError("nothing to watch")
        names = [s.name for s in sources]
        if len(set(names)) != len(names):
            raise WatchSpecError(f"source names must be unique: {', '.join(names)}")
        self.sources = list(sources)
        self.name = name
        self._own_client = client is None
        if client is None:
            from .client import Client
            client = Client()
        self.client = client
        self.max_failures = max(1, int(max_failures))
        self.since = since
        self.max_text = max_text
        self.include_self = include_self
        self.policy = policy or ReadOnlyPolicy.from_config(None)
        self.strict = strict
        self.say = say or (lambda _: None)
        self.clock = clock
        self.coalesce_ttl = coalesce_ttl
        self.backoff = 0.0
        self.state: dict[str, object] = {"version": 1, "watch": name, "sources": {}}
        self._runtime = {s.name: _Runtime() for s in self.sources}
        self._resolved: dict[tuple[str, str | None], tuple[str, str | None, bool]] = {}
        self._checked: set[tuple[str, str]] = set()
        self.floor: dict[str, str] = {}

    def __enter__(self) -> Watcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._own_client:
            close = getattr(self.client, "close", None)
            if callable(close):
                close()

    # -- state --

    def load_state(self, data: object) -> None:
        if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
            return
        self.state = {**data, "watch": self.name}
        for source in self.sources:
            saved = self._src_state(source)
            if isinstance(saved.get("floor"), str):
                self.floor[source.name] = str(saved["floor"])

    def _src_state(self, source: Source) -> dict[str, object]:
        sources = self.state.setdefault("sources", {})
        assert isinstance(sources, dict)
        return sources.setdefault(source.name, {"streams": {}, "parents": {}})

    def _seen(self, source: Source) -> dict[str, str]:
        seen = self.state.setdefault("seen", {})
        assert isinstance(seen, dict)
        return seen.setdefault(source.seen_as, {})

    def snapshot(self) -> dict[str, object]:
        """The state to save (JSON). Seen lists keep the newest MAX_SEEN ids."""
        seen = self.state.get("seen")
        if isinstance(seen, dict):
            for key, ids in seen.items():
                if isinstance(ids, dict) and len(ids) > MAX_SEEN:
                    seen[key] = dict(list(ids.items())[-MAX_SEEN:])
        return {**self.state, "saved_at": int(self.clock())}

    # -- scopes and calls --

    def _floor(self, source: Source) -> str:
        if self.since is None and source.name in self.floor:
            return self.floor[source.name]
        value = ""
        if self.since is not None:
            value = f"{self.since:.6f}"
        elif source.floor:
            value = render_text(source.floor, Scope(clock=self.clock))
        self.floor[source.name] = value
        self._src_state(source)["floor"] = value
        return value

    def _scope(self, source: Source, cursor: str = "", **roots: object) -> Scope:
        runtime = self._runtime[source.name]
        return Scope({}, {"params": source.params, "setup": runtime.setup, **roots}, cursor, self._floor(source), self.clock)

    def _bind(self, source: Source, spec: CallSpec, input: dict[str, object]) -> tuple[Call, bool]:
        """The call to dispatch: the server key resolved once to its exact name (and profile folder), after the
        policy check on the tool and on a resource call's server."""
        key = spec.server
        target_key = key
        if spec.resource is not None or (not key and spec.tool == "ReadMcpResourceTool"):
            target_key = str(input.get("server") or key)
        server, profile, exact = self._resolve(target_key, spec.profile) if target_key else ("", spec.profile, True)
        names = [n for n in (target_key, server) if n]
        if (spec.tool, target_key) not in self._checked:
            verdict = self.policy.classify(spec.tool, names)
            blocked = not verdict.allowed and (self.strict or "read_only.deny" in verdict.reason
                                               or "write or action word" in verdict.reason)
            if blocked:
                raise WatchSpecError(f"source {source.name!r}: {spec.tool} on {target_key or 'built-in'} is not a read "
                                     f"({verdict.reason}); a watch calls it again and again, so it only runs reads "
                                     "(permit a read tool with read_only.allow in the config)")
            self._checked.add((spec.tool, target_key))
        if spec.resource is not None:
            return Call("", "ReadMcpResourceTool", {**input, "server": server or target_key}, profile), exact
        if not key and spec.tool == "ReadMcpResourceTool" and target_key:
            return Call("", spec.tool, {**input, "server": server or target_key}, profile), exact
        return Call(server if key else "", spec.tool, input, profile), exact

    def _resolve(self, key: str, profile: str | None) -> tuple[str, str | None, bool]:
        """(exact server name, profile path, exact?) for a key. With a per-source profile, the key routes in that
        profile by name."""
        cache_key = (key, profile)
        if cache_key not in self._resolved:
            resolve = getattr(self.client, "resolve", None)
            if profile is not None or not callable(resolve):
                self._resolved[cache_key] = (key, profile, False)
            else:
                try:
                    entry = resolve(key)
                except Exception as exc:
                    raise WatchError(f"server {key!r}: {exc}") from exc
                self._resolved[cache_key] = (str(entry.name), str(entry.profile.path), True)
        return self._resolved[cache_key]

    def _plan(self, source: Source, spec: CallSpec, scope: Scope, *, stream: str = "main", setup: SetupSpec | None = None,
              parent: str = "", baseline: bool = False) -> _Plan:
        input: dict[str, object] = _render_input(spec.input, scope)
        if spec.resource is not None:
            input = {"uri": render_text(spec.resource, scope)}
        if "{{" in spec.server:  # a recipe may let the user pick the server: "server": "{{params.server}}"
            spec = dataclasses.replace(spec, server=render_text(spec.server, scope))
        call, exact = self._bind(source, spec, input)
        ttl = spec.coalesce_ttl if spec.coalesce_ttl is not None else (
            self.coalesce_ttl if self.coalesce_ttl is not None else DEFAULT_COALESCE_TTL)
        return _Plan(source, spec, call, exact, ttl, stream=stream, scope=scope, setup=setup, parent=parent, baseline=baseline)

    def _execute(self, plans: Sequence[_Plan]) -> list[list[str] | ToolFailed]:
        """Run plans in parallel (grouped by coalescing TTL and exactness), follow `paginate` and `parser_cmd`.
        Returns each plan's answer pages, or its failure."""
        results: list[list[str] | ToolFailed] = [[] for _ in plans]
        pending = list(range(len(plans)))
        calls = {i: plans[i].call for i in pending}
        pages = {i: 0 for i in pending}
        while pending:
            outcomes = self._dispatch([(plans[i], calls[i]) for i in pending])
            nxt: list[int] = []
            for i, outcome in zip(pending, outcomes, strict=True):
                current = results[i]
                if isinstance(current, ToolFailed):
                    continue
                if isinstance(outcome, ToolFailed):
                    results[i] = outcome
                    continue
                text = str(outcome)
                spec = plans[i].spec
                if spec.parser_cmd:
                    try:
                        text = _run_parser(spec.parser_cmd, text)
                    except WatchError as exc:
                        results[i] = ToolFailed(calls[i], str(exc))
                        continue
                current.append(text)
                pages[i] += 1
                cursor = _next_page(str(outcome), spec.paginate) if spec.paginate else ""
                if cursor and pages[i] < _int((spec.paginate or {}).get("max_pages"), 3):
                    param = str((spec.paginate or {})["param"])
                    call = calls[i]
                    calls[i] = Call(call.server, call.tool, {**call.input, param: cursor}, call.profile)
                    nxt.append(i)
            pending = nxt
        return results

    def _dispatch(self, items: Sequence[tuple[_Plan, Call]]) -> list[Answer | ToolFailed]:
        out: list[Answer | ToolFailed | None] = [None] * len(items)
        groups: dict[tuple[float, bool], list[int]] = {}
        for index, (plan, _) in enumerate(items):
            groups.setdefault((plan.ttl, plan.exact), []).append(index)
        for (ttl, exact), indexes in groups.items():
            calls = [items[i][1] for i in indexes]
            try:
                answers = self.client.call_each(calls, coalesce_ttl=ttl, exact=exact)
            except Exception as exc:  # a lost daemon or worker fails every call of the batch, not the watch
                answers = [ToolFailed(c, f"{type(exc).__name__}: {exc}") for c in calls]
            for i, answer in zip(indexes, answers, strict=True):
                out[i] = answer
        return [a if a is not None else ToolFailed(items[i][1], "no answer") for i, a in enumerate(out)]

    # -- polling --

    def due(self, now: float | None = None) -> list[Source]:
        moment = self.clock() if now is None else now
        return [s for s in self.sources if self._runtime[s.name].due <= moment]

    def next_due(self) -> float:
        return min(self._runtime[s.name].due for s in self.sources)

    def poll(self, sources: Sequence[Source] | None = None, *, interval: float = DEFAULT_INTERVAL) -> list[Event]:
        """Poll `sources` (default: every source that is due) once and return the new events. Raises WatchError when
        a source failed `max_failures` times in a row (or stayed rate-limited)."""
        chosen = list(sources) if sources is not None else self.due()
        self.backoff = 0.0
        now = self.clock()
        for source in chosen:
            self._runtime[source.name].due = now + (source.interval or interval)
        healthy = self._run_setup(chosen)
        events: list[Event] = []
        plans: list[_Plan] = []
        for source in healthy:
            try:
                plans += self._poll_plans(source)
            except (ExtractError, WatchSpecError) as exc:
                raise WatchSpecError(f"source {source.name!r}: {exc}") from None
        results = self._execute(plans)
        fan_plans: list[_Plan] = []
        by_source: dict[str, list[tuple[_Plan, list[str] | ToolFailed]]] = {}
        for plan, result in zip(plans, results, strict=True):
            by_source.setdefault(plan.source.name, []).append((plan, result))
        for source in healthy:
            items = by_source.get(source.name, [])
            failed = [r for _, r in items if isinstance(r, ToolFailed)]
            if items and len(failed) == len(items):
                self._failed(source, failed[0])
                continue
            for _, result in items:
                if isinstance(result, ToolFailed):
                    self.say(f"{source.name}: one read failed: {_short(result.reason)}")
            runtime = self._runtime[source.name]
            runtime.failures = runtime.rate_limits = 0
            try:
                new, fans = self._process(source, [(p, r) for p, r in items if not isinstance(r, ToolFailed)],
                                          complete=not failed)
            except ExtractError as exc:
                self._failed(source, ToolFailed(Call(source.poll.server, source.poll.tool, {}), f"cannot extract records: {exc}"))
                continue
            events += new
            fan_plans += fans
            runtime.polls += 1
        if fan_plans:
            events += self._run_fanout(fan_plans)
        return events

    def _run_setup(self, sources: Sequence[Source]) -> list[Source]:
        """Run due setup steps, in waves (step N of every source in parallel; later steps can use earlier ones).
        Returns the sources whose setup is complete."""
        healthy = list(sources)
        depth = max((len(s.setup) for s in sources), default=0)
        now = self.clock()
        for index in range(depth):
            plans: list[_Plan] = []
            for source in healthy:
                if index >= len(source.setup):
                    continue
                step = source.setup[index]
                runtime = self._runtime[source.name]
                fresh = step.name in runtime.setup and (step.refresh_every is None
                                                        or now - runtime.setup_at.get(step.name, 0) < step.refresh_every)
                if fresh:
                    continue
                try:
                    plans.append(self._plan(source, step.call, self._scope(source), setup=step))
                except ExtractError as exc:
                    raise WatchSpecError(f"source {source.name!r} setup {step.name}: {exc}") from None
            if not plans:
                continue
            results = self._execute(plans)
            for plan, result in zip(plans, results, strict=True):
                source, step = plan.source, plan.setup
                assert step is not None
                runtime = self._runtime[source.name]
                if source not in healthy:
                    continue
                if isinstance(result, ToolFailed):
                    if step.name in runtime.setup:  # a refresh failed: keep the old value
                        self.say(f"{source.name}: setup {step.name} refresh failed: {_short(result.reason)}")
                        runtime.setup_at[step.name] = now
                        continue
                    healthy.remove(source)
                    self._failed(source, result, what=f"setup {step.name}")
                    continue
                try:
                    records = [r for page in result for r in extract(page, step.extract, self._scope(source))]
                except ExtractError as exc:
                    raise WatchSpecError(f"source {source.name!r} setup {step.name}: {exc}") from None
                if not records and step.required and not step.many:
                    healthy.remove(source)
                    self._failed(source, ToolFailed(plan.call, f"setup {step.name} found nothing in: {_short(''.join(result))}"),
                                 what=f"setup {step.name}")
                    continue
                runtime.setup[step.name] = records if step.many else (records[0] if records else {})
                runtime.setup_at[step.name] = now
        return healthy

    def _poll_plans(self, source: Source) -> list[_Plan]:
        state = self._src_state(source)
        streams = state.setdefault("streams", {})
        assert isinstance(streams, dict)
        if not source.foreach:
            stream = streams.get("main") or {}
            return [self._plan(source, source.poll, self._scope(source, str(stream.get("cursor", ""))), stream="main")]
        items: dict[str, object] = {}
        base = self._scope(source)
        for path in source.foreach:
            found = base.name(path)
            for item in found if isinstance(found, list) else [found] if found not in (None, "", {}) else []:
                key = render_text(source.foreach_key, base.child({}, item=item))
                if key and key not in items:
                    items[key] = item
        plans = []
        for key, item in list(items.items())[: source.foreach_max]:
            stream = streams.get(f"item:{key}") or {}
            scope = self._scope(source, str(stream.get("cursor", "")), item=item)
            plans.append(self._plan(source, source.poll, scope, stream=f"item:{key}"))
        return plans

    def _records(self, source: Source, pages: Sequence[str], spec: Mapping[str, object], scope: Scope) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        for page in pages:
            if source.parser is not None:
                parsed = source.parser(page)
                if isinstance(parsed, str):
                    records += extract(parsed, spec, scope)
                elif isinstance(parsed, list):
                    records += [dict(r) if isinstance(r, dict) else {"value": r} for r in parsed]
                else:
                    raise ExtractError("parser must return a list of records or text")
            else:
                records += extract(page, spec, scope)
        return records

    def _process(self, source: Source, items: Sequence[tuple[_Plan, list[str] | ToolFailed]], *, complete: bool
                 ) -> tuple[list[Event], list[_Plan]]:
        state = self._src_state(source)
        streams = state.setdefault("streams", {})
        parents = state.setdefault("parents", {})
        assert isinstance(streams, dict) and isinstance(parents, dict)
        events: list[Event] = []
        fans: list[_Plan] = []
        present: set[str] = set()
        for plan, pages in items:
            assert not isinstance(pages, ToolFailed) and plan.scope is not None
            stream = streams.setdefault(plan.stream, {})
            baseline = not stream.get("polled") and not source.initial
            records = self._records(source, pages, source.extract, plan.scope)
            new, top = self._diff(source, records, stream, plan.scope, baseline=baseline, id_t=source.id,
                                  cursor_t=source.cursor, fp_t=source.fingerprint, emit=source.emit)
            events += new
            stream["polled"] = True
            if source.fanout is not None:
                for record, rid in top:
                    present.add(rid)
                    plan_ = self._fan_plan(source, record, rid, parents=parents, scope=plan.scope, baseline=baseline)
                    if plan_ is not None:
                        fans.append(plan_)
        if source.fanout is not None:
            fans = fans[: source.fanout.max]
            if complete:
                for pid in [p for p in parents if p not in present]:
                    del parents[pid]
        return events, fans

    def _fan_plan(self, source: Source, record: dict[str, object], rid: str, *, parents: dict[str, object], scope: Scope,
                  baseline: bool) -> _Plan | None:
        fan = source.fanout
        assert fan is not None
        rscope = scope.child(record)
        if not matches(record, fan.when, rscope):
            return None
        trigger = render_text(fan.trigger, rscope)
        known = parents.get(rid)
        info = known if isinstance(known, dict) else {}
        if info.get("polled") and info.get("trigger") == trigger:
            return None
        if not info and baseline and not fan.prime and self.since is None:
            # Seen in the baseline poll: remember its trigger and read it when that changes. (With --since it is read
            # now; its children are checked against the time floor.)
            parents[rid] = {"trigger": trigger, "cursor": "", "polled": True}
            return None
        # A parent read for the first time with `prime` is a baseline read: only later changes report children. Its
        # trigger is stored only after a successful read, so a failed read is retried.
        prime = fan.prime and not info.get("polled")
        cscope = Scope(record, {**scope.roots, "parent": record}, str(info.get("cursor", "")), scope.floor, self.clock)
        plan = self._plan(source, fan.call, cscope, parent=rid, baseline=prime)
        plan.stream = trigger  # the trigger to store once the fanout read succeeded
        return plan

    def _run_fanout(self, plans: Sequence[_Plan]) -> list[Event]:
        results = self._execute(plans)
        events: list[Event] = []
        for plan, result in zip(plans, results, strict=True):
            source, fan = plan.source, plan.source.fanout
            assert fan is not None and plan.scope is not None
            if isinstance(result, ToolFailed):
                self.say(f"{source.name}: fanout read for {plan.parent} failed (retried next poll): {_short(result.reason)}")
                continue
            parents = self._src_state(source).setdefault("parents", {})
            assert isinstance(parents, dict)
            info = parents.setdefault(plan.parent, {"trigger": "", "cursor": "", "polled": False})
            try:
                records = self._records(source, result, fan.extract, plan.scope)
            except ExtractError as exc:
                self.say(f"{source.name}: fanout answer for {plan.parent} unreadable: {exc}")
                continue
            new, _ = self._diff(source, records, info, plan.scope, baseline=plan.baseline,
                                id_t=fan.id or source.id, cursor_t=fan.cursor or source.cursor,
                                fp_t=fan.fingerprint or source.fingerprint, emit={**source.emit, **fan.emit})
            info["trigger"] = plan.stream
            info["polled"] = True
            events += new
        return events

    def _diff(self, source: Source, records: Sequence[dict[str, object]], stream: dict[str, object], scope: Scope, *,
              baseline: bool, id_t: str, cursor_t: str | None, fp_t: str | None, emit: Mapping[str, object]
              ) -> tuple[list[Event], list[tuple[dict[str, object], str]]]:
        seen = self._seen(source)
        floor = to_number(scope.floor) if scope.floor else None
        keyed: list[tuple[dict[str, object], str, str, str]] = []
        for record in records:
            rscope = scope.child(record)
            rid = render_text(id_t, rscope)
            if not rid:
                continue
            cursor = render_text(cursor_t, rscope) if cursor_t else ""
            fp = fingerprint(render(fp_t, rscope) if fp_t else record)
            keyed.append((record, rid, cursor, fp))
        keyed.sort(key=lambda k: (to_number(k[2]) is None, to_number(k[2]) or 0.0))
        events: list[Event] = []
        top: list[tuple[dict[str, object], str]] = []
        best = str(stream.get("cursor", ""))
        for record, rid, cursor, fp in keyed:
            top.append((record, rid))
            if cursor and _greater(cursor, best):
                best = cursor
            known = seen.get(rid)
            change = ""
            if known is None:
                number = to_number(cursor) if cursor else None
                # A floor decides by time, so nothing after the start is lost; otherwise the first poll is the baseline.
                old = number <= floor if floor is not None and number is not None else baseline and self.since is None
                if not old:
                    change = "new"
            elif known != fp and source.edits:
                change = "edited"
            seen.pop(rid, None)
            seen[rid] = fp  # newest last, so trimming keeps recent ids
            if change and self._keep(source, record, scope):
                events.append(self._event(source, record, rid, change=change, fp=fp, scope=scope, emit=emit))
        if best:
            stream["cursor"] = best
        return events, top

    def _keep(self, source: Source, record: Mapping[str, object], scope: Scope) -> bool:
        rscope = scope.child(record)
        if not matches(record, source.where, rscope):
            return False
        if not self.include_self and not matches(record, source.not_self, rscope):
            return False
        return contains_any(record, source.contains, source.contains_field) and regex_any(record, source.regex, source.contains_field)

    def _event(self, source: Source, record: Mapping[str, object], rid: str, *, change: str, fp: str, scope: Scope,
               emit: Mapping[str, object]) -> Event:
        merged: dict[str, object] = dict(record)
        rscope = scope.child(record)
        for key, template in emit.items():
            merged[key] = render(template, rscope)
        text = merged.get("text")
        if isinstance(text, str) and self.max_text and len(text) > self.max_text:
            merged["text"] = text[: self.max_text - 1] + "…"
        return Event(event_id(source.name, rid, change, fp), change, self.name, source.name, rid, merged)

    def _failed(self, source: Source, error: ToolFailed, what: str = "read") -> None:
        runtime = self._runtime[source.name]
        reason = _short(error.reason)
        if any(marker in reason.lower() for marker in RATE_LIMIT_MARKERS):
            runtime.rate_limits += 1
            limit = self.max_failures * 5
            self.backoff = max(self.backoff, min(RATE_LIMIT_MAX_WAIT, RATE_LIMIT_WAIT * runtime.rate_limits))
            runtime.due = max(runtime.due, self.clock() + self.backoff)
            self.say(f"{source.name}: rate limited ({runtime.rate_limits}/{limit}), next poll in {self.backoff:g}s")
            if runtime.rate_limits >= limit:
                raise WatchError(f"{source.name}: rate limited {limit} times in a row: {reason}")
            return
        runtime.failures += 1
        self.say(f"{source.name}: {what} failed ({runtime.failures}/{self.max_failures}): {reason}")
        if runtime.failures >= self.max_failures:
            raise WatchError(f"{source.name}: {self.max_failures} failed reads in a row: {reason}")


def _greater(a: str, b: str) -> bool:
    if not b:
        return True
    x, y = to_number(a), to_number(b)
    if x is not None and y is not None:
        return x > y
    return a > b


def _short(text: str, limit: int = 300) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _next_page(text: str, spec: Mapping[str, object] | None) -> str:
    if not spec:
        return ""
    if spec.get("cursor_path"):
        try:
            value = lookup(json.loads(text), str(spec["cursor_path"]))
        except ValueError:
            value = None
        return to_text(value) if value not in (None, "", False) else ""
    match = re.search(str(spec["cursor_regex"]), text)
    return (match.group(1) if match and match.re.groups else match.group(0) if match else "") or ""


def _run_parser(command: str, text: str) -> str:
    try:
        done = subprocess.run(command, shell=True, input=text, capture_output=True, text=True, timeout=PARSER_TIMEOUT,
                              check=False)
    except subprocess.TimeoutExpired:
        raise WatchError(f"parser_cmd did not finish in {PARSER_TIMEOUT:g}s") from None
    except OSError as exc:
        raise WatchError(f"parser_cmd could not run: {exc}") from None
    if done.returncode != 0:
        raise WatchError(f"parser_cmd exited {done.returncode}: {_short(done.stderr)}")
    return done.stdout


# --- Building a watch -----------------------------------------------------------------------------------------


@dataclass(slots=True)
class Options:
    """How a watch runs. Command-line flags win over a named watch's keys, which win over the recipe's."""

    follow: bool = False
    once: bool = False
    interval: float | None = None
    timeout: float | None = None
    max_failures: int = 3
    state: Path | None = None
    since: float | None = None
    include_self: bool = False
    exec: str = ""
    webhook: str = ""
    webhook_secret: str = ""
    cooldown: float = 0.0
    max_text: int = 4000
    exit_nonzero_on_changes: bool = False


UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_duration(value: object) -> float:
    """`90` (seconds), `90s`, `15m`, `2h`, `3d`."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        if text and text[-1] in UNITS:
            return float(text[:-1]) * UNITS[text[-1]]
        return float(text)
    except ValueError:
        raise WatchSpecError(f"not a duration: {value!r} (use 90, 90s, 15m, 2h or 3d)") from None


def parse_since(value: object, now: float | None = None) -> float:
    """`2h` (ago), an epoch number, or an ISO date/time."""
    text = str(value).strip()
    moment = time.time() if now is None else now
    if text and text[-1] in UNITS and text[:-1].replace(".", "", 1).isdigit():
        return moment - parse_duration(text)
    number = to_number(text)
    if number is not None:
        return number
    try:
        return datetime.fromisoformat(text).astimezone().timestamp()
    except ValueError:
        raise WatchSpecError(f"--since: not a duration, epoch or ISO time: {value!r}") from None


def _options_from(raw: Mapping[str, object], base: Options) -> Options:
    """Apply a named watch's option keys (hyphens or underscores) onto `base`."""
    out = Options(**{f: getattr(base, f) for f in Options.__dataclass_fields__})
    for key, value in raw.items():
        name = key.replace("-", "_")
        if name in ("follow", "once", "include_self", "exit_nonzero_on_changes"):
            setattr(out, name, bool(value))
        elif name in ("interval", "cooldown"):
            setattr(out, name, parse_duration(value))
        elif name == "timeout":
            out.timeout = parse_duration(value)
        elif name in ("max_failures", "max_text"):
            setattr(out, name, _int(value, getattr(out, name)))
        elif name == "state":
            out.state = Path(str(value)).expanduser()
        elif name == "since":
            out.since = parse_since(value)
        elif name in ("exec", "webhook", "webhook_secret"):
            setattr(out, name, str(value))
    return out


@dataclass(slots=True)
class Built:
    name: str
    sources: list[Source]
    options: Options
    interval: float


def _source_from_entry(name: str, entry: Mapping[str, object], params: Mapping[str, object], recipe_file: str | None,
                       filters: Filters) -> Source:
    if "recipe" in entry:
        recipe = find_recipe(str(entry["recipe"]), recipe_file)
        merged = {k: v for k, v in recipe.items() if k != "name"}
        for key, value in entry.items():
            if key not in SOURCE_KEYS or key in ("recipe", "params", "name"):
                continue
            if key in LIST_KEYS and key in merged:  # filters add to the recipe's own
                merged[key] = [*_string_list(merged[key], key), *_string_list(value, key)]
            else:
                merged[key] = value
        return compile_source(name, merged, {**_mapping(entry.get("params"), "params"), **params}, filters)
    return compile_source(name, entry, {**_mapping(entry.get("params"), "params"), **params}, filters)


def build_watch(*, name: str | None = None, recipe: str | None = None, recipe_file: str | None = None,
                spec: Mapping[str, object] | None = None, params: Mapping[str, object] | None = None,
                config: Config | None = None, filters: Filters | None = None, options: Options | None = None,
                overrides: Mapping[str, object] | None = None) -> Built:
    """Compile a watch from exactly one of: a named watch in the config (`name`), a recipe (`recipe` / `recipe_file`)
    or an ad-hoc source `spec`. `overrides` are option keys given on the command line (they win)."""
    flt = filters or Filters()
    given = dict(params or {})
    base = options or Options()
    if name is not None and recipe is None and spec is None and recipe_file is None:
        cfg = config if config is not None else load_config()
        try:
            entry = cfg.watch(name)
        except ConfigError as exc:
            raise WatchSpecError(str(exc)) from None
        opts = _options_from({k: v for k, v in entry.items() if k in WATCH_OPTION_KEYS or k == "interval"}, base)
        raw_sources = entry.get("sources")
        if raw_sources is not None:
            if not isinstance(raw_sources, dict) or not raw_sources:
                raise WatchSpecError(f"watches.{name}.sources must be a non-empty object of sources")
            shared = {k: v for k, v in entry.items() if k in ("where", "contains", "regex", "not_self", "edits")}
            sources = []
            for sname, sentry in raw_sources.items():
                if not isinstance(sentry, dict):
                    raise WatchSpecError(f"watches.{name}.sources.{sname} must be an object")
                sources.append(_source_from_entry(str(sname), {**shared, **sentry}, {}, recipe_file, flt))
            if given:
                raise WatchSpecError(f"watch {name!r} has several sources; set parameters per source in the config")
        else:
            sources = [_source_from_entry(name, entry, given, recipe_file, flt)]
        opts = _options_from(overrides or {}, opts)
        interval = opts.interval or min((s.interval or DEFAULT_INTERVAL for s in sources), default=DEFAULT_INTERVAL)
        return Built(name, sources, opts, interval)
    if recipe is not None or recipe_file is not None:
        found = find_recipe(recipe or "", recipe_file)
        label = str(found.get("name") or recipe or "recipe")
        opts = _options_from(overrides or {}, base)
        group = found.get("sources")
        if isinstance(group, dict):
            sources = [_source_from_entry(str(k), _mapping(v, f"sources.{k}"), given if len(group) == 1 else {}, recipe_file, flt)
                       for k, v in group.items()]
        else:
            sources = [compile_source(label, {k: v for k, v in found.items() if k != "name"}, given, flt)]
        interval = opts.interval or min((s.interval or DEFAULT_INTERVAL for s in sources), default=DEFAULT_INTERVAL)
        return Built(label, sources, opts, interval)
    if spec is None:
        raise WatchSpecError("nothing to watch: give a named watch, @recipe, or <server> <tool>")
    label = str(spec.get("name") or "watch")
    source = compile_source(label, {k: v for k, v in spec.items() if k != "name"}, given, flt)
    opts = _options_from(overrides or {}, base)
    return Built(label, [source], opts, opts.interval or source.interval or DEFAULT_INTERVAL)


# --- Actions ----------------------------------------------------------------------------------------------------


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _loopback(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def post_webhook(url: str, secret: str, payload: Mapping[str, object]) -> int:
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "claude-mcp-call-watch",
               "X-Watch-Event-Id": str(payload.get("event_id", ""))}
    if secret:
        headers["X-Watch-Signature"] = sign(secret, body)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    # A loopback receiver never goes through a proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if _loopback(url) else urllib.request.build_opener()
    with opener.open(request, timeout=WEBHOOK_TIMEOUT) as response:
        return int(response.status)


def expand_secret(value: str) -> str:
    """`${VAR}` (and `${VAR:-default}`) from the environment."""
    try:
        return str(expand(value, None, "webhook secret"))
    except ConfigError as exc:
        raise WatchSpecError(str(exc)) from None


class Actions:
    """`--exec` and `--webhook` for batches. A webhook that fails is retried (a few times right away, then with the
    next batch: pending events are kept in the state). `--exec` is never retried: it could repeat a side effect."""

    def __init__(self, options: Options, say: Callable[[str], None], watch: str):
        self.options = options
        self.say = say
        self.watch = watch
        self.secret = expand_secret(options.webhook_secret) if options.webhook_secret else ""
        self.last = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.options.exec or self.options.webhook)

    def webhook(self, events: Sequence[Event], attempts: int = WEBHOOK_ATTEMPTS) -> bool:
        if not self.options.webhook:
            return True
        payload = batch_payload(events, self.watch)
        for attempt in range(attempts):
            try:
                status = post_webhook(self.options.webhook, self.secret, payload)
                self.say(f"webhook {status} for {len(events)} event(s)")
                return True
            except (urllib.error.URLError, OSError, ValueError) as exc:
                self.say(f"webhook failed (attempt {attempt + 1}/{attempts}): {exc}")
                if attempt + 1 < attempts:
                    time.sleep(min(8.0, 2.0 ** attempt))
        return False

    def run_exec(self, events: Sequence[Event]) -> None:
        if not self.options.exec:
            return
        payload = json.dumps(batch_payload(events, self.watch), ensure_ascii=False)
        try:
            done = subprocess.run(self.options.exec, shell=True, input=payload, text=True, timeout=EXEC_TIMEOUT, check=False)
            self.say(f"exec exited {done.returncode} for {len(events)} event(s)")
        except subprocess.TimeoutExpired:
            self.say(f"exec did not finish in {EXEC_TIMEOUT:g}s")
        except OSError as exc:
            self.say(f"exec could not run: {exc}")


# --- Running -----------------------------------------------------------------------------------------------------


def _decode_event(raw: object) -> Event | None:
    if not isinstance(raw, dict):
        return None
    meta = {"event_id", "change", "watch", "source", "key"}
    record = {k: v for k, v in raw.items() if k not in meta}
    return Event(str(raw.get("event_id")), str(raw.get("change")), str(raw.get("watch")), str(raw.get("source")),
                 str(raw.get("key")), record)


def run(built: Built, *, client: CallClient | None = None, out: IO[str] | None = None, err: IO[str] | None = None,
        pretty: bool = False, policy: ReadOnlyPolicy | None = None, strict: bool = False,
        coalesce_ttl: float | None = None, clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Run a compiled watch the way the CLI does. Returns the exit code: 0 (events, or --follow/--once done),
    1 (a source keeps failing), 3 (--timeout with no event; --once with nothing new prints `[]` and exits 0), 5 (--once
    with changes and --exit-nonzero-on-changes)."""
    stdout = out or sys.stdout
    say = log_to(err or sys.stderr)
    opts = built.options
    if opts.follow and opts.once:
        raise WatchSpecError("--follow and --once cannot be used together")
    path = opts.state
    if path is None and (opts.follow or opts.once):
        path = state_path(built.name)
    actions = Actions(opts, say, built.name)
    watcher = Watcher(built.sources, name=built.name, client=client, max_failures=opts.max_failures, since=opts.since,
                      max_text=opts.max_text, include_self=opts.include_self, policy=policy, strict=strict, say=say,
                      clock=clock, coalesce_ttl=coalesce_ttl)
    pending: list[Event] = []  # webhook deliveries to retry
    to_exec: list[Event] = []  # events waiting for --exec (cooldown); --exec itself is never retried
    if path is not None and path.exists():
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise WatchError(f"cannot read state {path}: {exc}") from None
        watcher.load_state(saved)
        pending = [e for e in (_decode_event(r) for r in (saved.get("pending") or [])) if e is not None]
        to_exec = [e for e in (_decode_event(r) for r in (saved.get("pending_exec") or [])) if e is not None]

    def save() -> None:
        if path is not None:
            write_atomic(path, {**watcher.snapshot(), "pending": [e.to_json() for e in pending],
                                "pending_exec": [e.to_json() for e in to_exec]})

    def emit(value: object, one_line: bool) -> None:
        stdout.write(json.dumps(value, ensure_ascii=False, indent=None if one_line or not pretty else 2) + "\n")
        stdout.flush()

    deadline = clock() + opts.timeout if opts.timeout is not None else None
    stop = threading.Event()
    previous = None
    if threading.current_thread() is threading.main_thread():
        def on_term(*_: object) -> None:
            stop.set()
            raise KeyboardInterrupt
        previous = signal.signal(signal.SIGTERM, on_term)
    labels = ", ".join(s.name for s in built.sources)
    try:
        if opts.once:
            events = watcher.poll(built.sources, interval=built.interval)
            save()
            emit([e.to_json() for e in events], False)
            if not any(watcher._runtime[s.name].polls for s in built.sources):
                say(f"{built.name}: every source failed; the saved state is unchanged")
                return EXIT_FAILED
            if events:
                actions.run_exec(events)
                actions.webhook(events)
            return EXIT_CHANGES if events and opts.exit_nonzero_on_changes else EXIT_OK
        first = True
        while True:
            events = watcher.poll(interval=built.interval)
            if first and not any(watcher._runtime[s.name].polls for s in built.sources):
                pass  # every source failed its first poll: keep trying (fail-fast counts it)
            elif first:
                first = False
                say(f"{built.name}: watching {labels} every {built.interval:g}s (no model calls)")
            save()
            if opts.follow:
                if events:
                    emit(batch_payload(events, built.name), True)
                    if opts.exec:
                        to_exec += events
                    if opts.webhook:
                        pending += events
                if (to_exec or pending) and clock() - actions.last >= opts.cooldown:
                    if to_exec:
                        actions.run_exec(to_exec)
                        to_exec = []
                    if pending and actions.webhook(pending, attempts=1):
                        pending = []
                    actions.last = clock()
                    save()
            elif events:
                emit([e.to_json() for e in events], False)
                actions.run_exec(events)
                actions.webhook(events)
                return EXIT_OK
            now = clock()
            if deadline is not None and now >= deadline:
                say(f"{built.name}: timeout with no match" if not opts.follow else f"{built.name}: timeout")
                return EXIT_TIMEOUT if not opts.follow else EXIT_OK
            wait = max(0.0, watcher.next_due() - now, watcher.backoff if watcher.backoff else 0.0)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - now))
            sleep(wait)
    except KeyboardInterrupt:
        if opts.follow or stop.is_set():
            return EXIT_OK
        raise
    except WatchSpecError:
        raise
    except WatchError as exc:
        say(f"{built.name}: error: {exc}")
        return EXIT_FAILED
    finally:
        with contextlib.suppress(OSError):
            save()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        watcher.close()


def watch(server: str | None = None, tool: str | None = None, input: Mapping[str, object] | None = None, *,
          recipe: str | None = None, recipe_file: str | None = None, name: str | None = None,
          spec: Mapping[str, object] | None = None, params: Mapping[str, object] | None = None,
          resource: str | None = None, extract: Mapping[str, object] | None = None, id: str | None = None,
          fingerprint: str | None = None, cursor: str | None = None, where: Sequence[str] = (),
          contains: Sequence[str] = (), regex: Sequence[str] = (), edits: bool = False, initial: bool = False,
          include_self: bool = False, since: float | str | None = None, interval: float | None = None,
          timeout: float | None = None, once: bool = False, state: str | os.PathLike[str] | None = None,
          max_failures: int = 3, parser: Callable[[str], object] | None = None, client: CallClient | None = None,
          coalesce_ttl: float | None = None, say: Callable[[str], None] | None = None) -> Iterator[list[Event]]:
    """Yield each non-empty batch of events, until `timeout` (seconds) or forever. `once` polls one time (against
    `state`) and yields that batch, even when empty.

        for events in watch(recipe="chat-thread", params={"url": "https://..."}, contains=["approved"]):
            print(events[0]["author"], events[0]["text"])

        for events in watch("tracker", "search_issues", {"query": "assignee = me"}, extract={"items": "issues"},
                            id="{{key}}", fingerprint="{{fields.updated}}", edits=True):
            ...

    Raises WatchError when a source keeps failing, WatchSpecError for a bad spec. `parser` turns an answer's text
    into records (a list of dicts) or into text for `extract`."""
    if server is not None or resource is not None:
        adhoc: dict[str, object] = {"server": server or "", "tool": tool or "", "input": dict(input or {})}
        if resource is not None:
            adhoc = {"resource": {"server": server or "", "uri": resource}}
        adhoc |= {"extract": dict(extract or {}), "id": id or "{{id}}"}
        if fingerprint:
            adhoc["fingerprint"] = fingerprint
        if cursor:
            adhoc["cursor"] = cursor
        spec = {**adhoc, **(spec or {})}
    options = Options(interval=interval, timeout=timeout, max_failures=max_failures, include_self=include_self,
                      since=parse_since(since) if since is not None else None, once=once,
                      state=Path(state).expanduser() if state is not None else None)
    built = build_watch(name=name, recipe=recipe, recipe_file=recipe_file, spec=spec if name is None and recipe is None
                        and recipe_file is None else None, params=params, options=options,
                        filters=Filters(where, contains, regex, edits or None, initial or None, parser))
    opts = built.options
    path = opts.state
    with Watcher(built.sources, name=built.name, client=client, max_failures=opts.max_failures, since=opts.since,
                 max_text=opts.max_text, include_self=opts.include_self, say=say, coalesce_ttl=coalesce_ttl) as watcher:
        if path is not None and path.exists():
            with contextlib.suppress(OSError, ValueError):
                watcher.load_state(json.loads(path.read_text()))
        deadline = time.monotonic() + opts.timeout if opts.timeout is not None else None
        while True:
            events = watcher.poll(built.sources if once else None, interval=built.interval)
            if path is not None:
                write_atomic(path, watcher.snapshot())
            if once:
                yield events
                return
            if events:
                yield events
            if deadline is not None and time.monotonic() >= deadline:
                return
            wait = max(0.0, watcher.next_due() - time.time(), watcher.backoff)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - time.monotonic()))
            time.sleep(wait)
