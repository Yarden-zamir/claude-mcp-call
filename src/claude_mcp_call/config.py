"""Optional `~/.config/claude-mcp-call/config.json` and Claude Code profile discovery.

Every key is optional; a missing file means defaults. Example:

    {
      "default_profile": "default",
      "profiles": {"work": "~/.claude-work"},
      "aliases": {"docs": "claude.ai Example Docs"},
      "deny": ["claude.ai Chat"],
      "read_only": {"allow": ["*_preview"], "deny": ["*_send_*"], "servers": ["mail"]},
      "watches": {"radar": {"server": "chat", "tool": "read_channel", "webhook_secret": "${RADAR_SECRET}"}}
    }

`${VAR}` (and `${VAR:-default}`) expand from the environment. `watches` expand only when one is used, so a
missing secret of one watch never breaks the rest of the config.
"""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "Config",
    "ConfigError",
    "Profile",
    "config_path",
    "discover_profiles",
    "expand",
    "load_config",
    "resolve_profile",
]

TOP_LEVEL_KEYS = frozenset({"$schema", "default_profile", "profiles", "aliases", "deny", "read_only", "servers", "show_hidden", "watches"})
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
DEFAULT_PROFILE = "default"


class ConfigError(ValueError):
    """The config file is invalid. The message names the path of the bad value."""


@dataclass(frozen=True, slots=True)
class Profile:
    """One Claude Code login folder. `path` None would mean the inherited default; discovery always resolves it."""

    name: str
    path: Path
    source: str  # "default", "glob", "env" or "config"

    @property
    def config_dir(self) -> Path | None:
        """The CLAUDE_CONFIG_DIR value for this profile: None for ~/.claude, which Claude Code uses without it."""
        return None if self.path == (Path.home() / ".claude").resolve() else self.path


@dataclass(frozen=True, slots=True)
class Config:
    default_profile: str | None = None
    profiles: Mapping[str, Path] = field(default_factory=dict)
    aliases: Mapping[str, str] = field(default_factory=dict)
    deny: tuple[str, ...] = ()
    read_only_allow: tuple[str, ...] = ()
    read_only_deny: tuple[str, ...] = ()
    read_only_servers: tuple[str, ...] = ()
    show_hidden: bool = False
    servers: tuple[str, ...] | None = None  # the only servers offered; None offers every server
    raw_watches: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    path: Path | None = None

    def watch(self, name: str, env: Mapping[str, str] | None = None) -> dict[str, object]:
        """One watch with `${VAR}` expanded now."""
        if name not in self.raw_watches:
            raise ConfigError(f"no watch named {name!r} (watches: {', '.join(sorted(self.raw_watches)) or 'none'})")
        value = expand(dict(self.raw_watches[name]), env, f"watches.{name}")
        if not isinstance(value, dict):
            raise ConfigError(f"watches.{name} must be an object")
        return value


def config_path(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    source = os.environ if env is None else env
    base = Path(source["XDG_CONFIG_HOME"]) if source.get("XDG_CONFIG_HOME") else (home or Path.home()) / ".config"
    return base / "claude-mcp-call" / "config.json"


def expand(value: object, env: Mapping[str, str] | None = None, where: str = "") -> object:
    """Expand `${VAR}` and `${VAR:-default}` in every string. A missing variable without a default is an error."""
    source = os.environ if env is None else env
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            if name in source:
                return source[name]
            if default is not None:
                return default
            raise ConfigError(f"{where or 'value'}: environment variable {name} is not set")
        return _VAR.sub(replace, value)
    if isinstance(value, list):
        return [expand(v, source, f"{where}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {k: expand(v, source, f"{where}.{k}" if where else str(k)) for k, v in value.items()}
    return value


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(str(v) for v in value)


def _string_map(value: object, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ConfigError(f"{where} must be an object of strings")
    return {str(k): str(v) for k, v in value.items()}


def parse_config(data: object, env: Mapping[str, str] | None = None, path: Path | None = None) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(data) - TOP_LEVEL_KEYS)
    if unknown:
        raise ConfigError(f"unknown keys: {', '.join(unknown)} (allowed: {', '.join(sorted(TOP_LEVEL_KEYS - {'$schema'}))})")
    eager = expand({k: v for k, v in data.items() if k != "watches"}, env)
    if not isinstance(eager, dict):
        raise ConfigError("config must be a JSON object")
    default_profile = eager.get("default_profile")
    if default_profile is not None and not isinstance(default_profile, str):
        raise ConfigError("default_profile must be a string")
    profiles: dict[str, Path] = {}
    raw_profiles = eager.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ConfigError("profiles must be an object")
    for name, entry in raw_profiles.items():
        raw = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(raw, str) or not raw:
            raise ConfigError(f"profiles.{name} must be a path or {{\"path\": ...}}")
        profiles[str(name)] = Path(raw).expanduser()
    read_only = eager.get("read_only", {})
    if not isinstance(read_only, dict) or set(read_only) - {"allow", "deny", "servers"}:
        raise ConfigError("read_only must be an object with optional allow, deny and servers lists")
    show_hidden = eager.get("show_hidden", False)
    if not isinstance(show_hidden, bool):
        raise ConfigError("show_hidden must be true or false")
    watches = data.get("watches", {})
    if not isinstance(watches, dict) or not all(isinstance(v, dict) for v in watches.values()):
        raise ConfigError("watches must be an object of objects")
    return Config(
        default_profile=default_profile,
        profiles=profiles,
        aliases=_string_map(eager.get("aliases", {}), "aliases"),
        deny=_strings(eager.get("deny", []), "deny"),
        read_only_allow=_strings(read_only.get("allow", []), "read_only.allow"),
        read_only_deny=_strings(read_only.get("deny", []), "read_only.deny"),
        read_only_servers=_strings(read_only.get("servers", []), "read_only.servers"),
        show_hidden=show_hidden,
        servers=_strings(eager["servers"], "servers") if "servers" in eager else None,
        raw_watches={str(k): v for k, v in watches.items()},
        path=path,
    )


def load_config(path: Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Load the config file. A missing file gives the defaults; an invalid one raises ConfigError."""
    target = path or config_path(env)
    try:
        text = target.read_text()
    except FileNotFoundError:
        return Config(path=target)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{target}: invalid JSON: {exc}") from exc
    try:
        return parse_config(data, env, target)
    except ConfigError as exc:
        raise ConfigError(f"{target}: {exc}") from exc


def _profile_name(path: Path) -> str:
    name = path.name
    if name == ".claude":
        return DEFAULT_PROFILE
    return name.removeprefix(".claude-").removeprefix(".") or name


def discover_profiles(config: Config | None = None, env: Mapping[str, str] | None = None,
                      home: Path | None = None) -> list[Profile]:
    """Claude Code profiles: `~/.claude`, every `~/.claude-*` folder with `settings.json`, `.credentials.json` or
    `.claude.json`, `$CLAUDE_CONFIG_DIR`, and the profiles in the config (which win on a name clash)."""
    source = os.environ if env is None else env
    root = home or Path.home()
    found: dict[str, Profile] = {}
    by_path: dict[Path, str] = {}

    def add(name: str, path: Path, origin: str, override: bool = False) -> None:
        resolved = path.expanduser().resolve()
        if resolved in by_path:
            if not override:
                return
            found.pop(by_path[resolved], None)
        if name in found and not override:
            name = f"{name}-{len(found)}"
        if name in found:
            by_path.pop(found[name].path, None)
        found[name] = Profile(name, resolved, origin)
        by_path[resolved] = name

    default = root / ".claude"
    if default.is_dir():
        add(DEFAULT_PROFILE, default, "default")
    for candidate in sorted(root.glob(".claude-*")):
        if candidate.is_dir() and any(
            (candidate / marker).is_file() for marker in ("settings.json", ".credentials.json", ".claude.json")
        ):
            add(_profile_name(candidate), candidate, "glob")
    env_dir = source.get("CLAUDE_CONFIG_DIR")
    if env_dir and Path(env_dir).expanduser().is_dir():
        add(_profile_name(Path(env_dir).expanduser()), Path(env_dir), "env")
    for name, path in (config.profiles if config else {}).items():
        add(name, path, "config", override=True)
    return sorted(found.values(), key=lambda p: (p.name != DEFAULT_PROFILE, p.name))


def is_path(spec: str) -> bool:
    """Whether a profile is given as a folder, such as `~/.claude-work` or `C:\\Users\\me\\.claude`, not as a name."""
    return "/" in spec or os.sep in spec or spec.startswith((".", "~"))


def resolve_profile(spec: str | None, profiles: list[Profile], config: Config | None = None) -> Profile:
    """A profile by name or path. None picks `default_profile`, then the default ~/.claude profile."""
    wanted = spec or (config.default_profile if config else None) or DEFAULT_PROFILE
    for profile in profiles:
        if profile.name == wanted:
            return profile
    path = Path(wanted).expanduser()
    if is_path(wanted):
        resolved = path.resolve()
        for profile in profiles:
            if profile.path == resolved:
                return profile
        if resolved.is_dir():
            return Profile(_profile_name(resolved), resolved, "path")
    names = ", ".join(p.name for p in profiles) or "none"
    raise ConfigError(f"unknown profile {wanted!r} (profiles: {names}); pass a name or a CLAUDE_CONFIG_DIR path")
