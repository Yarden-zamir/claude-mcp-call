"""The fail-closed read-only classifier: for every server with `--read-only`, and always for the servers in the
config's `read_only.servers`.

Claude Code strips MCP `annotations` (`readOnlyHint`) from the tools it offers, so read-only mode decides by name,
before anything runs:

1. `read_only.deny` globs from the config block a tool; then `read_only.allow` globs permit it.
2. A tool whose name contains a write or action word anywhere (`send`, `create`, `update`, `navigate`, ...) is
   blocked.
3. A remaining tool is permitted only when its name starts with a read prefix (`get_*`, `list_*`, `read_*`,
   `search_*`, ...), optionally after a prefix naming its own server (`chat_read_channel` on server `chat`), or is
   exactly one of a few read-only names (`whoami`, `ping`, `status`, `health`, the MCP resource tools).
4. Everything else is blocked: `mark_as_read`, `change_status` and `clear_list` contain read words, but not as the
   leading verb, so they fail closed.

Names are split into lowercase words at `_`, `-`, `.`, `/`, spaces and camelCase boundaries
(`searchTrackerIssues` -> search, tracker, issues). A word matches only as a whole word: `posts` is not `post`,
`settings` is not `set`. A server prefix is recognized only from the servers the caller names (the key used and the
full server name, including each `plugin:a:b` part and the name after `claude.ai `). Globs (fnmatch, case-sensitive)
match the tool name, or `<server>/<tool>` where server is the key used (alias or slug) or the full server name.
"""

import fnmatch
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .config import Config
from .registry import derive_slug

__all__ = ["READ_NAMES", "READ_PREFIXES", "WRITE_WORDS", "ReadOnlyPolicy", "Verdict", "server_prefixes", "words"]

# Section 8 of the design: any of these (as whole words, or word sequences) blocks the tool.
WRITE_WORDS: tuple[str, ...] = (
    "send", "post", "create", "add", "new", "write", "edit", "update", "set", "put", "patch", "delete", "remove",
    "drop", "archive", "close", "reopen", "resolve", "transition", "merge", "assign", "schedule", "upload",
    "complete", "respond", "reply", "comment", "react", "run", "exec", "execute", "trigger", "install", "uninstall",
    "navigate", "click", "type", "form_input", "javascript", "computer", "file_upload", "tabs_create", "tabs_close",
    "resize",
)
# Read prefixes (`get_*`, ...): permitted when the name starts with one, after an optional server prefix.
READ_PREFIXES: tuple[str, ...] = (
    "get", "list", "read", "search", "find", "fetch", "query", "describe", "inspect", "check", "show", "view",
    "lookup", "resolve", "diff", "analyze", "suggest", "validate", "count", "tabs_context", "read_console",
    "read_network",
)
# Read-only names: permitted only as the whole name (after an optional server prefix).
READ_NAMES: tuple[str, ...] = ("whoami", "ping", "status", "health", "list_connected_browsers", "get_page_text", "read_page",
                               "ListMcpResourcesTool", "ReadMcpResourceTool")

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEP = re.compile(r"[^A-Za-z0-9]+")


def words(name: str) -> tuple[str, ...]:
    """`chat_read_channel` -> (chat, read, channel); `ListMcpResourcesTool` -> (list, mcp, resources, tool)."""
    return tuple(w.lower() for part in _SEP.split(name) for w in _CAMEL.split(part) if w)


def _contains(haystack: Sequence[str], needle: Sequence[str]) -> bool:
    n = len(needle)
    return any(tuple(haystack[i:i + n]) == tuple(needle) for i in range(len(haystack) - n + 1))


def _first(name_words: Sequence[str], vocabulary: Iterable[str]) -> str | None:
    for entry in vocabulary:
        if _contains(name_words, words(entry)):
            return entry
    return None


CONNECTOR_PREFIX = "claude.ai "


def server_prefixes(servers: Iterable[str]) -> set[tuple[str, ...]]:
    """Word sequences a tool name may start with to name its own server: each server name or key, every part of a
    `plugin:a:b` name, and a connector's name without `claude.ai `."""
    out: set[tuple[str, ...]] = set()
    for server in servers:
        candidates = [server, server.removeprefix(CONNECTOR_PREFIX), server.removeprefix("claude-in-")]
        if server.startswith("plugin:"):
            candidates += server.split(":")[1:]
        out.update(w for c in candidates if (w := words(c)))
    return out


def _stems(name_words: tuple[str, ...], servers: Iterable[str]) -> list[tuple[str, ...]]:
    """The name, and the name without each server prefix it starts with (something must remain)."""
    stems = [name_words]
    for prefix in server_prefixes(servers):
        if len(name_words) > len(prefix) and name_words[: len(prefix)] == prefix:
            stems.append(name_words[len(prefix):])
    return stems


def _read_match(stems: Sequence[tuple[str, ...]]) -> str | None:
    for stem in stems:
        for name in READ_NAMES:
            if stem == words(name):
                return f"read-only name {name!r}"
        for prefix in READ_PREFIXES:
            p = words(prefix)
            if stem[: len(p)] == p:
                return f"read prefix '{prefix}_*'"
    return None


# What the registry appends to a slug on a clash (`chat-claudeai`, `chat-2`).
_CLASH_SUFFIX = re.compile(r"-(?:(?:plugin|user|project|local|dynamic|claudeai|server)(?:-\d+)?|\d+)$")


def _server_patterns(config: Config) -> tuple[str, ...]:
    """The configured `read_only.servers` in every form a call can name them. A clash slug (`chat-claudeai`) also
    covers its bare slug: the full name alone cannot tell the two apart, so the rule covers too much, never too little."""
    out: dict[str, None] = {}
    for entry in config.read_only_servers:
        for name in (entry, config.aliases.get(entry, entry)):
            slug = derive_slug(name) if not set(name) & set("*?[") else name
            out |= dict.fromkeys((name, slug, _CLASH_SUFFIX.sub("", slug)))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Verdict:
    allowed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


@dataclass(frozen=True, slots=True)
class ReadOnlyPolicy:
    """`allow` and `deny` are the config's `read_only` globs. `enabled=False` permits every tool, except on `servers`,
    which are always read-only."""

    enabled: bool = True
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    servers: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, config: Config | None, *, enabled: bool = True) -> ReadOnlyPolicy:
        if config is None:
            return cls(enabled)
        return cls(enabled, tuple(config.read_only_allow), tuple(config.read_only_deny), _server_patterns(config))

    @property
    def restricts(self) -> bool:
        """Whether read-only mode covers every server or at least one."""
        return self.enabled or bool(self.servers)

    @property
    def source(self) -> str:
        """What turned read-only mode on, for messages."""
        return "--read-only" if self.enabled else "read_only.servers in the config"

    def covers(self, servers: Iterable[str]) -> bool:
        """Whether read-only mode holds for a server that goes by these names."""
        if self.enabled:
            return True
        names = {n for s in servers if s for n in (s, derive_slug(s))}
        return any(fnmatch.fnmatchcase(n, pattern) for pattern in self.servers for n in names)

    def classify(self, tool: str, servers: Iterable[str] = ()) -> Verdict:
        """Whether `tool` may run in read-only mode, and why. `servers` are names the tool's server goes by (the key
        used and the full name), for `<server>/<tool>` globs."""
        servers = [s for s in servers if s]
        if not self.covers(servers):
            return Verdict(True, "read-only mode is off")
        subjects = [tool, *(f"{s}/{tool}" for s in servers)]
        for pattern in self.deny:
            if any(fnmatch.fnmatchcase(s, pattern) for s in subjects):
                return Verdict(False, f"blocked by config read_only.deny {pattern!r}")
        for pattern in self.allow:
            if any(fnmatch.fnmatchcase(s, pattern) for s in subjects):
                return Verdict(True, f"allowed by config read_only.allow {pattern!r}")
        name_words = words(tool)
        if (verb := _first(name_words, WRITE_WORDS)) is not None:
            return Verdict(False, f"blocked: write or action word {verb!r}")
        if (match := _read_match(_stems(name_words, servers))) is not None:
            return Verdict(True, f"allowed: {match}")
        return Verdict(False, "blocked: the name does not start with a read prefix (read-only mode fails closed)")

    def allows(self, tool: str, servers: Iterable[str] = ()) -> bool:
        return self.classify(tool, servers).allowed
