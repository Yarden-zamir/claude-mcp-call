import json
from pathlib import Path

import pytest
from portable import in_profile

from claude_mcp_call.config import Config, Profile
from claude_mcp_call.engine import ServerInfo, ToolSpec
from claude_mcp_call.registry import (
    Registry,
    RegistryError,
    derive_slug,
    diagnose,
    enabled_plugins,
    offers,
    precedence_denies,
)

DEFAULT = Profile("default", Path.home().resolve() / ".claude", "default")
WORK = Profile("work", Path("/p/.claude-work"), "glob")


@pytest.mark.parametrize(("name", "slug"), [
    ("plugin:slack:slack", "slack"),
    ("plugin:atlassian:atlassian", "atlassian"),
    ("plugin:tools:github", "tools-github"),
    ("claude.ai Microsoft 365", "microsoft-365"),
    ("claude-in-chrome", "chrome"),
    ("atuin", "atuin"),
    ("My_Server.v2", "my-server-v2"),
])
def test_derive_slug(name: str, slug: str) -> None:
    assert derive_slug(name) == slug


def test_precedence_denies_connectors_that_duplicate_plugins() -> None:
    servers = [ServerInfo("plugin:slack:slack", "connected", "plugin"), ServerInfo("claude.ai Slack", "connected", "claudeai"),
               ServerInfo("claude.ai Notion", "connected", "claudeai"), ServerInfo("atuin", "connected", "user")]
    assert precedence_denies(servers) == ["claude.ai Slack"]
    assert precedence_denies(servers[1:], plugins=["notion"]) == ["claude.ai Notion"]


def test_enabled_plugins(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text(json.dumps({"enabledPlugins": {"slack@official": True, "jira@x": False}}))
    assert enabled_plugins(tmp_path) == ["slack"]
    assert enabled_plugins(tmp_path / "missing") == []


def test_slug_clash_plugin_wins() -> None:
    reg = Registry()
    reg.add(DEFAULT, [ServerInfo("claude.ai Slack", "connected", "claudeai"), ServerInfo("plugin:slack:slack", "connected", "plugin")])
    assert reg.slugs() == {"plugin:slack:slack": "slack", "claude.ai Slack": "slack-claudeai"}
    assert reg.resolve("slack").name == "plugin:slack:slack"
    assert reg.resolve("slack-claudeai").name == "claude.ai Slack"


def test_routing_across_profiles_and_diagnostics() -> None:
    reg = Registry(Config(aliases={"m365": "claude.ai Microsoft 365"}))
    spec = ToolSpec("claude.ai Microsoft 365", "get_me", "mcp__claude_ai_Microsoft_365__get_me", "me", {"type": "object"})
    reg.add(DEFAULT, [ServerInfo("claude.ai Microsoft 365", "needs-auth", "claudeai"), ServerInfo("atuin", "connected", "user")])
    reg.add(WORK, [ServerInfo("claude.ai Microsoft 365", "connected", "claudeai"), ServerInfo("atuin", "connected", "user")], [spec])
    entry = reg.resolve("m365")
    assert (entry.profile.name, entry.slug) == ("work", "microsoft-365")
    assert reg.schema("microsoft-365", "get_me").input_schema == {"type": "object"}
    with pytest.raises(RegistryError, match="no tool 'nope'"):
        reg.schema("m365", "nope")
    with pytest.raises(RegistryError, match="connected in several profiles"):
        reg.resolve("atuin")
    reg.config = Config(default_profile="work", aliases={"m365": "claude.ai Microsoft 365"})
    assert reg.resolve("atuin").profile.name == "work"
    assert reg.resolve("atuin", profile="default").profile.name == "default"
    with pytest.raises(RegistryError, match="claude mcp login"):
        reg.resolve("m365", profile="default")
    with pytest.raises(RegistryError, match="unknown server 'ghost'"):
        reg.resolve("ghost")
    rows = reg.as_rows()
    assert {(r["slug"], r["profile"], r["status"]) for r in rows} >= {("microsoft-365", "default", "needs-auth")}
    assert any("claude mcp login" in d for d in reg.diagnostics())


def test_diagnose_messages() -> None:
    assert diagnose(ServerInfo("a", "connected")) is None
    assert diagnose(ServerInfo("x y", "needs-auth"), WORK) == (
        f"x y in profile 'work' needs login: run `{in_profile('/p/.claude-work', "claude mcp login 'x y'")}`")
    spaced = Profile("odd", Path("/p/my profile"), "config")
    failed = diagnose(ServerInfo("a$b", "failed", error="HTTP 410"), spaced)
    assert failed is not None and "HTTP 410" in failed
    assert f"`{in_profile('/p/my profile', "claude mcp get 'a$b'")}`" in failed
    pending = diagnose(ServerInfo("a", "pending"))
    assert pending is not None and "connect_timeout" in pending


def test_denies_merge_config_and_precedence(tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text(json.dumps({"enabledPlugins": {"slack@official": True}}))
    profile = Profile("p", tmp_path, "glob")
    reg = Registry(Config(deny=("claude.ai Dead",)))
    reg.add(profile, [ServerInfo("claude.ai Slack", "connected", "claudeai")])
    assert reg.denies(profile) == ["claude.ai Dead", "claude.ai Slack"]


@pytest.mark.parametrize("entry", ["chat", "plugin:chat:chat", "talk", "ch*"])
def test_only_offered_servers_exist(entry: str, tmp_path: Path) -> None:
    config = Config(servers=(entry,), aliases={"talk": "plugin:chat:chat"} if entry == "talk" else {})
    registry, profile = Registry(config), Profile("default", tmp_path, "test")
    registry.add(profile, [ServerInfo("plugin:chat:chat", "connected"), ServerInfo("claude.ai Colleague", "connected")],
                 [ToolSpec("claude.ai Colleague", "read", "mcp__claude_ai_Colleague__read", "", {})])
    assert [e.name for e in registry.entries()] == ["plugin:chat:chat"]
    for key in ("colleague", "claude.ai Colleague"):
        with pytest.raises(RegistryError, match="unknown server"):
            registry.resolve(key, exact=key.startswith("claude"))
    assert registry.denies(profile) == ["claude.ai Colleague"]  # so later workers do not start it


def test_an_empty_list_offers_nothing_and_no_list_offers_all() -> None:
    assert not offers(Config(servers=()), "docs") and offers(Config(), "docs")


def test_add_replaces_a_profile() -> None:
    reg = Registry()
    reg.add(DEFAULT, [ServerInfo("a", "connected")])
    reg.add(DEFAULT, [ServerInfo("b", "connected")])
    assert [e.name for e in reg.entries()] == ["b"]


def test_advertised_slugs_round_trip_over_exact_names() -> None:
    reg = Registry()
    reg.add(DEFAULT, [ServerInfo("plugin:chat:chat", "connected", "plugin"), ServerInfo("chat", "connected", "user"),
                      ServerInfo("claude.ai Chat", "connected", "claudeai")])
    slugs = reg.slugs()
    assert slugs == {"plugin:chat:chat": "chat", "chat": "chat-user", "claude.ai Chat": "chat-claudeai"}
    for name, slug in slugs.items():
        assert reg.resolve(slug).name == name
    assert reg.resolve("plugin:chat:chat").name == "plugin:chat:chat"
    assert reg.resolve("claude.ai Chat").name == "claude.ai Chat"


def test_aliases_beat_slugs_and_may_target_a_slug() -> None:
    reg = Registry(Config(aliases={"chat": "chat-user", "c": "claude.ai Chat", "dead": "ghost"}))
    reg.add(DEFAULT, [ServerInfo("plugin:chat:chat", "connected", "plugin"), ServerInfo("chat", "connected", "user"),
                      ServerInfo("claude.ai Chat", "connected", "claudeai")])
    assert reg.resolve("chat").name == "chat"
    assert reg.resolve("c").name == "claude.ai Chat"
    with pytest.raises(RegistryError, match="unknown server 'dead'"):
        reg.resolve("dead")


def test_alias_keys_reserve_their_slug() -> None:
    reg = Registry(Config(aliases={"one": "two"}))
    reg.add(DEFAULT, [ServerInfo("one", "connected", "user"), ServerInfo("two", "connected", "user")])
    assert reg.slugs() == {"one": "one-user", "two": "two"}
    for entry in reg.entries():
        assert reg.resolve(entry.slug).name == entry.name  # every advertised slug round-trips
    assert reg.resolve("one").name == "two"  # the alias wins
    assert reg.resolve("one-user").name == "one"


def test_self_alias_keeps_the_bare_slug() -> None:
    reg = Registry(Config(aliases={"one": "one"}))
    reg.add(DEFAULT, [ServerInfo("one", "connected", "user")])
    assert reg.slugs() == {"one": "one"} and reg.resolve("one").name == "one"


@pytest.mark.parametrize("aliases", [
    {"chat": "chat"},
    {"chat": "plugin:chat:chat"},
    {"chat": "chat-user"},
    {"chat-user": "chat"},
    {"chat-user": "plugin:chat:chat"},
    {"chat-plugin": "chat", "chat": "claude.ai Chat"},
    {"chat-claudeai": "chat-user", "chat-user": "chat-claudeai"},
    {"one": "two"},
])
def test_every_advertised_slug_resolves_to_its_owner(aliases: dict[str, str]) -> None:
    reg = Registry(Config(aliases=aliases))
    reg.add(DEFAULT, [ServerInfo("plugin:chat:chat", "connected", "plugin"), ServerInfo("chat", "connected", "user"),
                      ServerInfo("claude.ai Chat", "connected", "claudeai"), ServerInfo("one", "connected", "user"),
                      ServerInfo("two", "connected", "user")])
    slugs = reg.slugs()
    assert len(set(slugs.values())) == len(slugs)
    for name, slug in slugs.items():
        assert reg.resolve(slug).name == name, (slug, name)


def test_alias_to_an_exact_name_keeps_that_servers_slug() -> None:
    reg = Registry(Config(aliases={"chat": "chat"}))
    reg.add(DEFAULT, [ServerInfo("plugin:chat:chat", "connected", "plugin"), ServerInfo("chat", "connected", "user")])
    assert reg.slugs() == {"plugin:chat:chat": "chat-plugin", "chat": "chat"}
    assert reg.resolve("chat").name == "chat" and reg.resolve("chat-plugin").name == "plugin:chat:chat"
