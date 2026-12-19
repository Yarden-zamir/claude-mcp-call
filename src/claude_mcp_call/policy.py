"""The fail-closed `--read-only` classifier.

Claude Code strips MCP `annotations` (`readOnlyHint`) from the tools it offers, so read-only mode decides by name,
before anything runs:

1. `read_only.deny` globs from the config block a tool; then `read_only.allow` globs permit it.
2. A tool whose name contains a write or action word (`send`, `create`, `update`, `navigate`, ...) is blocked.
3. A remaining tool is permitted only when its name contains a read word (`get`, `list`, `read`, `search`, ...) or
   is one of a few read-only names (`whoami`, `ping`, `status`, `health`, the MCP resource tools).
4. Everything else is blocked.

Names are split into lowercase words at `_`, `-`, `.`, `/`, spaces and camelCase boundaries, so `chat_read_channel`,
`searchTrackerIssuesUsingQuery` and `ListMcpResourcesTool` all classify by their verbs. A word matches only as a whole
word: `posts` is not `post`, `settings` is not `set`. Globs (fnmatch, case-sensitive) match the tool name, or
`<server>/<tool>` where server is the key used (alias or slug) or the full server name.
"""

import fnmatch
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .config import Config

__all__ = ["READ_NAMES", "READ_WORDS", "WRITE_WORDS", "ReadOnlyPolicy", "Verdict", "words"]

# Section 8 of the design: any of these (as whole words, or word sequences) blocks the tool.
WRITE_WORDS: tuple[str, ...] = (
    "send", "post", "create", "add", "new", "write", "edit", "update", "set", "put", "patch", "delete", "remove",
    "drop", "archive", "close", "reopen", "resolve", "transition", "merge", "assign", "schedule", "upload",
    "complete", "respond", "reply", "comment", "react", "run", "exec", "execute", "trigger", "install", "uninstall",
    "navigate", "click", "type", "form_input", "javascript", "computer", "file_upload", "tabs_create", "tabs_close",
    "resize",
)
# Read prefixes (`get_*`, ...): permitted when one of these words (or word sequences) appears in the name.
READ_WORDS: tuple[str, ...] = (
    "get", "list", "read", "search", "find", "fetch", "query", "describe", "inspect", "check", "show", "view",
    "lookup", "resolve", "diff", "analyze", "suggest", "validate", "count", "tabs_context", "read_console",
    "read_network", "get_page_text", "read_page", "list_connected_browsers",
)
# Read-only names: permitted as a whole word too.
READ_NAMES: tuple[str, ...] = ("whoami", "ping", "status", "health", "ListMcpResourcesTool", "ReadMcpResourceTool")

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


@dataclass(frozen=True, slots=True)
class Verdict:
    allowed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.allowed


@dataclass(frozen=True, slots=True)
class ReadOnlyPolicy:
    """`allow` and `deny` are the config's `read_only` globs. `enabled=False` permits every tool."""

    enabled: bool = True
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, config: Config | None, *, enabled: bool = True) -> ReadOnlyPolicy:
        if config is None:
            return cls(enabled)
        return cls(enabled, tuple(config.read_only_allow), tuple(config.read_only_deny))

    def classify(self, tool: str, servers: Iterable[str] = ()) -> Verdict:
        """Whether `tool` may run in read-only mode, and why. `servers` are names the tool's server goes by (the key
        used and the full name), for `<server>/<tool>` globs."""
        if not self.enabled:
            return Verdict(True, "read-only mode is off")
        subjects = [tool, *(f"{s}/{tool}" for s in servers if s)]
        for pattern in self.deny:
            if any(fnmatch.fnmatchcase(s, pattern) for s in subjects):
                return Verdict(False, f"blocked by config read_only.deny {pattern!r}")
        for pattern in self.allow:
            if any(fnmatch.fnmatchcase(s, pattern) for s in subjects):
                return Verdict(True, f"allowed by config read_only.allow {pattern!r}")
        name_words = words(tool)
        if (verb := _first(name_words, WRITE_WORDS)) is not None:
            return Verdict(False, f"blocked: write or action word {verb!r}")
        if (verb := _first(name_words, READ_WORDS)) is not None:
            return Verdict(True, f"allowed: read word {verb!r}")
        if (verb := _first(name_words, READ_NAMES)) is not None:
            return Verdict(True, f"allowed: read-only name {verb!r}")
        return Verdict(False, "blocked: no read word in the name (read-only mode fails closed)")

    def allows(self, tool: str, servers: Iterable[str] = ()) -> bool:
        return self.classify(tool, servers).allowed
