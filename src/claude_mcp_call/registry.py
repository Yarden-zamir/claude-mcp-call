"""One server table across Claude Code profiles: short slugs, plugin-over-connector precedence, routing,
actionable diagnostics and schema lookup. Nothing here names a vendor: slugs derive from server names."""

import fnmatch
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Profile
from .engine import ServerInfo, ToolSpec, inspect_command, login_command

__all__ = [
    "Registry",
    "RegistryError",
    "ServerEntry",
    "derive_slug",
    "diagnose",
    "enabled_plugins",
    "precedence_denies",
]

CONNECTOR_PREFIX = "claude.ai "
# Lower wins a slug clash: plugins, then servers the user configured, then claude.ai connectors.
SOURCE_RANK = {"plugin": 0, "user": 1, "project": 1, "local": 1, "dynamic": 1, "claudeai": 2}


class RegistryError(LookupError):
    """A server name that resolves to nothing, to a server that cannot answer, or to several profiles."""


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def derive_slug(name: str) -> str:
    """`plugin:chat:chat` -> `chat`, `plugin:a:b` -> `a-b`, `claude.ai Example Docs` -> `example-docs`,
    `claude-in-chrome` -> `chrome`, anything else -> its slugified name."""
    if name.startswith("plugin:"):
        parts = name.split(":")
        if len(parts) == 3:
            return slugify(parts[1]) if slugify(parts[1]) == slugify(parts[2]) else slugify(f"{parts[1]}-{parts[2]}")
        return slugify(":".join(parts[1:]))
    if name.startswith(CONNECTOR_PREFIX):
        return slugify(name.removeprefix(CONNECTOR_PREFIX))
    if name.startswith("claude-in-"):
        return slugify(name.removeprefix("claude-in-"))
    return slugify(name) or name


def offers(config: Config, name: str) -> bool:
    """Whether the config's `servers` list, when it has one, names this server: by exact name, slug, alias or glob."""
    if config.servers is None:
        return True
    names = (name, derive_slug(name))
    wanted = {e for entry in config.servers for e in (entry, config.aliases.get(entry, entry))}
    return any(fnmatch.fnmatchcase(n, pattern) for pattern in wanted for n in names)


def is_connector(info: ServerInfo) -> bool:
    return info.source == "claudeai" or info.name.startswith(CONNECTOR_PREFIX)


def is_plugin(info: ServerInfo) -> bool:
    return info.source == "plugin" or info.name.startswith("plugin:")


def _rank(info: ServerInfo) -> int:
    if is_plugin(info):
        return 0
    if is_connector(info):
        return 2
    return SOURCE_RANK.get(info.source, 1)


def enabled_plugins(profile_dir: Path) -> list[str]:
    """Plugin names turned on in a profile's settings.json (`"chat@marketplace": true` gives `chat`)."""
    try:
        data = json.loads((profile_dir / "settings.json").read_text())
    except (OSError, ValueError):
        return []
    plugins = data.get("enabledPlugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return []
    return sorted({str(key).split("@", 1)[0] for key, on in plugins.items() if on is True})


def precedence_denies(servers: Iterable[ServerInfo], plugins: Iterable[str] = ()) -> list[str]:
    """claude.ai connectors that duplicate a plugin. Claude Code suppresses the plugin when both exist, so the
    connector goes in `deniedMcpServers`. `plugins` adds enabled plugin names whose server may be hidden."""
    infos = list(servers)
    plugin_slugs = {derive_slug(s.name) for s in infos if is_plugin(s)} | {slugify(p) for p in plugins}
    return sorted(s.name for s in infos if is_connector(s) and derive_slug(s.name) in plugin_slugs)


def diagnose(info: ServerInfo, profile: Profile | None = None) -> str | None:
    """None for a connected server, else what is wrong and the exact command that fixes it."""
    config_dir = profile.config_dir if profile else None
    where = f" in profile {profile.name!r}" if profile else ""
    match info.status:
        case "connected":
            return None
        case "needs-auth":
            return f"{info.name}{where} needs login: run `{login_command(info.name, config_dir)}`"
        case "failed":
            detail = f" ({info.error})" if info.error else ""
            return f"{info.name}{where} failed to connect{detail}; inspect it with `{inspect_command(info.name, config_dir)}`"
        case "pending":
            return f"{info.name}{where} is still connecting; retry, or raise connect_timeout"
        case "disabled":
            return f"{info.name}{where} is disabled; enable it in Claude Code (/mcp) or remove it from deny"
        case _:
            return f"{info.name}{where} has status {info.status!r}"


@dataclass(frozen=True, slots=True)
class ServerEntry:
    profile: Profile
    info: ServerInfo
    slug: str
    tools: tuple[ToolSpec, ...] = ()

    @property
    def name(self) -> str:
        return self.info.name

    @property
    def status(self) -> str:
        return self.info.status

    @property
    def diagnostic(self) -> str | None:
        return diagnose(self.info, self.profile)


class Registry:
    """Servers of every profile. Slugs are unique per server name; one name can live in several profiles."""

    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        self._servers: dict[tuple[str, str], tuple[Profile, ServerInfo]] = {}
        self._tools: dict[tuple[str, str], list[ToolSpec]] = {}
        self._profiles: dict[str, Profile] = {}
        self._unoffered: dict[str, set[str]] = {}

    def add(self, profile: Profile, servers: Iterable[ServerInfo], specs: Iterable[ToolSpec] = ()) -> None:
        """Replace what this registry knows about one profile. A server outside the config's `servers` does not exist
        here, so no listing shows it and no key or name reaches it."""
        servers = list(servers)
        self._unoffered[profile.name] = {i.name for i in servers if not offers(self.config, i.name)}
        servers = [i for i in servers if i.name not in self._unoffered[profile.name]]
        self._profiles[profile.name] = profile
        for key in [k for k in self._servers if k[0] == profile.name]:
            del self._servers[key]
            self._tools.pop(key, None)
        for info in servers:
            self._servers[(profile.name, info.name)] = (profile, info)
        for spec in specs:
            if spec.server and (profile.name, spec.server) in self._servers:
                self._tools.setdefault((profile.name, spec.server), []).append(spec)

    def slugs(self) -> dict[str, str]:
        """Server name -> slug, unique, and never an alias key unless that alias resolves to this very server.
        Aliases resolve first (exact target name, then slug, as in `_name_for`), so an alias key is advertised only
        for the server whose exact name is the alias target; an alias that targets a slug reserves its key for no
        server. On a clash the plugin keeps the bare slug; others get `-<source>`, then `-<n>`."""
        best: dict[str, ServerInfo] = {}
        for _, info in self._servers.values():
            if info.name not in best or _rank(info) < _rank(best[info.name]):
                best[info.name] = info
        aliases = self.config.aliases
        out: dict[str, str] = {}
        taken: set[str] = set()
        for info in sorted(best.values(), key=lambda i: (_rank(i), i.name)):
            base = derive_slug(info.name)

            def free(slug: str, name: str = info.name) -> bool:
                return slug not in taken and (slug not in aliases or aliases[slug] == name)

            slug = base
            if not free(slug):
                slug = f"{base}-{slugify(info.source) or 'server'}"
                n = 2
                while not free(slug):
                    slug = f"{base}-{n}"
                    n += 1
            taken.add(slug)
            out[info.name] = slug
        return out

    def entries(self) -> list[ServerEntry]:
        slugs = self.slugs()
        return sorted(
            (ServerEntry(p, i, slugs[i.name], tuple(self._tools.get((p.name, i.name), ()))) for p, i in self._servers.values()),
            key=lambda e: (e.slug, e.profile.name),
        )

    def _name_for(self, key: str, exact: bool = False) -> str | None:
        """Explicit alias, then advertised slug, then exact name -> server name. Slugs win over exact names so
        every slug that `slugs()` advertises resolves back to its own server; an alias target is a name or slug.
        `exact` accepts only an exact server name: a caller that authorized one server is never rerouted."""
        names = {i.name for _, i in self._servers.values()}
        if exact:
            return key if key in names else None
        by_slug = {slug: name for name, slug in self.slugs().items()}
        if key in self.config.aliases:
            target = self.config.aliases[key]
            return target if target in names else by_slug.get(target)
        if key in by_slug:
            return by_slug[key]
        return key if key in names else None

    def name_for(self, key: str, exact: bool = False) -> str | None:
        """The server name an alias, slug or name stands for (with `exact`, only an exact name), or None."""
        return self._name_for(key, exact)

    def resolve(self, key: str, profile: str | None = None, exact: bool = False) -> ServerEntry:
        """The entry for an alias, slug or name (with `exact`, only an exact name). Routes to the profile where it
        is connected; raises RegistryError with the fix when it is ambiguous, unknown, or cannot answer."""
        name = self._name_for(key, exact)
        if name is None:
            known = ", ".join(sorted(set(self.slugs().values()) | set(self.config.aliases))) or "none"
            raise RegistryError(f"unknown server {key!r} (servers: {known})")
        candidates = [e for e in self.entries() if e.name == name and (profile is None or e.profile.name == profile)]
        if not candidates:
            raise RegistryError(f"server {name!r} is not in profile {profile!r}")
        connected = [e for e in candidates if e.status == "connected"]
        if len(connected) == 1:
            return connected[0]
        if len(connected) > 1:
            preferred = [e for e in connected if e.profile.name == self.config.default_profile]
            if len(preferred) == 1:
                return preferred[0]
            names = ", ".join(e.profile.name for e in connected)
            raise RegistryError(f"server {name!r} is connected in several profiles ({names}); pass --profile or set default_profile")
        problems = "; ".join(d for e in candidates if (d := e.diagnostic))
        raise RegistryError(problems or f"server {name!r} is not connected")

    def schema(self, key: str, tool: str, profile: str | None = None) -> ToolSpec:
        entry = self.resolve(key, profile)
        for spec in entry.tools:
            if spec.name == tool:
                return spec
        names = ", ".join(s.name for s in entry.tools[:25]) or "none"
        raise RegistryError(f"server {entry.name!r} has no tool {tool!r} (tools: {names})")

    def denies(self, profile: Profile) -> list[str]:
        """deniedMcpServers for a worker of this profile: config `deny`, servers outside the config's
        `servers`, and connectors that duplicate a plugin."""
        infos = [i for p, i in self._servers.values() if p.name == profile.name]
        return sorted(set(self.config.deny) | self._unoffered.get(profile.name, set())
                      | set(precedence_denies(infos, enabled_plugins(profile.path))))

    def diagnostics(self) -> list[str]:
        return [d for e in self.entries() if (d := e.diagnostic)]

    def as_rows(self) -> list[Mapping[str, object]]:
        return [{"slug": e.slug, "name": e.name, "profile": e.profile.name, "status": e.status, "source": e.info.source,
                 "tools": len(e.tools), "diagnostic": e.diagnostic} for e in self.entries()]
