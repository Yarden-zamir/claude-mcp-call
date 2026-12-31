import json
from pathlib import Path

import pytest

from claude_mcp_call.config import (
    Config,
    ConfigError,
    config_path,
    discover_profiles,
    expand,
    load_config,
    parse_config,
    resolve_profile,
)


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    config = load_config(tmp_path / "none.json")
    assert config == Config(path=tmp_path / "none.json")


def test_config_path_honors_xdg(tmp_path: Path) -> None:
    assert config_path({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "claude-mcp-call" / "config.json"
    assert config_path({}, home=tmp_path) == tmp_path / ".config" / "claude-mcp-call" / "config.json"


def test_full_config_with_interpolation(tmp_path: Path) -> None:
    file = tmp_path / "config.json"
    file.write_text(json.dumps({
        "default_profile": "work",
        "profiles": {"work": "${PROFILE_HOME}/.claude-work", "lab": {"path": "~/lab"}},
        "aliases": {"m365": "claude.ai Microsoft 365"},
        "deny": ["claude.ai ${DUP:-Slack}"],
        "read_only": {"allow": ["*_preview"], "deny": ["*_send_*"], "servers": ["mail"]},
        "watches": {"radar": {"tool": "read", "secret": "${MISSING_SECRET}"}},
    }))
    config = load_config(file, {"PROFILE_HOME": "/p"})
    assert config.default_profile == "work"
    assert config.profiles["work"] == Path("/p/.claude-work")
    assert config.profiles["lab"] == Path("~/lab").expanduser()
    assert config.aliases == {"m365": "claude.ai Microsoft 365"}
    assert config.deny == ("claude.ai Slack",)
    assert config.read_only_allow == ("*_preview",) and config.read_only_deny == ("*_send_*",)
    assert config.read_only_servers == ("mail",)
    with pytest.raises(ConfigError, match=r"watches\.radar\.secret: environment variable MISSING_SECRET"):
        config.watch("radar", {})
    assert config.watch("radar", {"MISSING_SECRET": "s"}) == {"tool": "read", "secret": "s"}
    with pytest.raises(ConfigError, match="no watch named"):
        config.watch("nope", {})


@pytest.mark.parametrize(("data", "message"), [
    ([], "JSON object"),
    ({"bogus": 1}, "unknown keys: bogus"),
    ({"aliases": {"a": 1}}, "aliases must be an object of strings"),
    ({"deny": "x"}, "deny must be a list"),
    ({"profiles": {"w": 3}}, r"profiles\.w"),
    ({"read_only": {"maybe": []}}, "read_only"),
    ({"show_hidden": "yes"}, "show_hidden"),
    ({"servers": "docs"}, "servers"),
    ({"watches": {"w": 1}}, "watches"),
    ({"deny": ["${NOPE}"]}, r"deny\[0\]: environment variable NOPE"),
])
def test_invalid_configs_name_the_path(data: object, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(data, {})


def test_invalid_json_names_the_file(tmp_path: Path) -> None:
    file = tmp_path / "c.json"
    file.write_text("{")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_config(file)


def test_expand_nested() -> None:
    assert expand({"a": ["${X}", {"b": "$X ${Y:-d}"}], "n": 1}, {"X": "1"}) == {"a": ["1", {"b": "$X d"}], "n": 1}


def test_discover_profiles(tmp_path: Path) -> None:
    (tmp_path / ".claude").mkdir()
    work = tmp_path / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    creds = tmp_path / ".claude-creds"
    creds.mkdir()
    (creds / ".credentials.json").write_text("{}")
    dedicated = tmp_path / ".claude-cmcp"
    dedicated.mkdir()
    (dedicated / ".claude.json").write_text("{}")  # macOS Keychain login / `claude mcp add --scope user` writes only .claude.json
    (tmp_path / ".claude-empty").mkdir()  # no settings, no credentials, no .claude.json: skipped
    env_dir = tmp_path / "elsewhere"
    env_dir.mkdir()
    lab = tmp_path / "lab"
    lab.mkdir()
    config = Config(profiles={"lab": lab, "work2": work})
    profiles = discover_profiles(config, {"CLAUDE_CONFIG_DIR": str(env_dir)}, home=tmp_path)
    by_name = {p.name: (p.path, p.source) for p in profiles}
    assert by_name == {
        "default": ((tmp_path / ".claude").resolve(), "default"),
        "cmcp": (dedicated.resolve(), "glob"),
        "creds": (creds.resolve(), "glob"),
        "elsewhere": (env_dir.resolve(), "env"),
        "lab": (lab.resolve(), "config"),
        "work2": (work.resolve(), "config"),  # the config name wins for the same folder
    }
    assert profiles[0].name == "default"
    assert resolve_profile(None, profiles).name == "default"
    assert resolve_profile("lab", profiles).path == lab.resolve()
    assert resolve_profile(str(work), profiles).name == "work2"
    assert resolve_profile(None, profiles, Config(default_profile="creds")).name == "creds"
    with pytest.raises(ConfigError, match="unknown profile 'ghost'"):
        resolve_profile("ghost", profiles)


def test_default_profile_has_no_config_dir() -> None:
    profiles = discover_profiles(Config(), {}, home=Path.home())
    default = [p for p in profiles if p.name == "default"]
    if default:
        assert default[0].config_dir is None


def test_a_profile_folder_is_found_by_its_full_path(tmp_path: Path) -> None:
    """On Windows a full path has no slash: `C:\\Users\\me\\.claude`."""
    assert resolve_profile(str(tmp_path.resolve()), []).path == tmp_path.resolve()
    with pytest.raises(ConfigError, match="unknown profile 'work'"):
        resolve_profile("work", [])
