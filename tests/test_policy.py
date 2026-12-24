import json
from pathlib import Path

import pytest

from claude_mcp_call import ReadOnlyPolicy, load_config
from claude_mcp_call.config import parse_config
from claude_mcp_call.policy import server_prefixes, words

POLICY = ReadOnlyPolicy()

WRITES = [
    "slack_send_message", "slack_send_message_draft", "slack_schedule_message", "slack_add_reaction", "slack_create_canvas",
    "slack_update_canvas", "slack_complete_file_upload", "slack_get_file_upload_url", "slack_add_list_comment",
    "slack_update_list_record", "slack_create_conversation", "createJiraIssue", "editJiraIssue", "transitionJiraIssue",
    "addCommentToJiraIssue", "outlook_send_mail", "outlook_delete_event", "teams_reply_channel_message", "post_message",
    "put_object", "patch_item", "remove_member", "drop_table", "archive_channel", "close_issue", "reopen_issue",
    "resolve_issue", "merge_pr", "assign_ticket", "respond_to_event", "react", "run_query", "exec_command",
    "execute_sql", "trigger_build", "install_plugin", "uninstall_plugin", "navigate", "computer", "form_input",
    "javascript_tool", "tabs_create_mcp", "tabs_close_mcp", "file_upload", "upload_image", "resize_window",
    "new_page", "write_file", "set_status", "get_and_delete", "list_then_close", "typeText",
]
READS = [
    "get_me", "searchJiraIssuesUsingJql", "getAccessibleAtlassianResources", "lookupJiraAccountId", "fetch",
    "query_prometheus", "describe_table", "inspect_image", "check_datasources_health", "show_config", "view_page",
    "diff_tempo_traces", "analyze_loki_labels", "suggest_loki_alloy_label_config", "validate_provisioning_file",
    "count_rows", "tabs_context_mcp", "list_connected_browsers", "get_page_text", "read_page", "read_console_messages",
    "read_network_requests", "find", "ListMcpResourcesTool", "ReadMcpResourceTool", "whoami", "ping", "status",
    "health", "list_posts", "get_settings", "get_comments", "list_types", "get_closed_issues", "list",
]
# Vendor-prefixed names are reads only after a prefix that names their own server.
SERVER_READS = [
    ("slack_read_channel", ["slack", "plugin:slack:slack"]), ("slack_search_public", ["slack"]),
    ("slack_get_reactions", ["plugin:slack:slack"]), ("slack_list_user_channels", ["chat", "plugin:slack:slack"]),
    ("microsoft_365_get_me", ["claude.ai Microsoft 365"]), ("example_docs_read_page", ["example-docs"]),
    ("chrome_read_page", ["claude-in-chrome"]), ("chat_status", ["chat"]),
]
UNKNOWN = ["echo", "gif_creator", "browser_batch", "switch_browser", "select_browser", "hi", "do_thing", "x", "",
           "mark_as_read", "change_status", "clear_list", "slack_read_channel", "outlook_email_search", "status_change",
           "whoami_now", "archived_list", "my_get_thing", "health_check_reset"]
UNKNOWN_WITH_SERVER = [
    ("teams_list_channels", ["microsoft-365", "claude.ai Microsoft 365"]),  # `teams` does not name the server
    ("slack_read_channel", ["chat"]), ("chat_mark_as_read", ["chat"]), ("chat", ["chat"]),
    ("chat_chat_read", ["chat"]),
]


@pytest.mark.parametrize("tool", WRITES)
def test_write_and_action_words_are_blocked(tool: str) -> None:
    verdict = POLICY.classify(tool)
    assert not verdict and verdict.reason.startswith("blocked: write"), (tool, verdict)


@pytest.mark.parametrize("tool", READS)
def test_read_words_are_allowed(tool: str) -> None:
    verdict = POLICY.classify(tool)
    assert verdict and verdict.reason.startswith("allowed"), (tool, verdict)


@pytest.mark.parametrize(("tool", "servers"), SERVER_READS)
def test_read_prefix_after_own_server_prefix(tool: str, servers: list[str]) -> None:
    verdict = POLICY.classify(tool, servers)
    assert verdict and verdict.reason.startswith("allowed"), (tool, verdict)


@pytest.mark.parametrize("tool", UNKNOWN)
def test_unknown_tools_fail_closed(tool: str) -> None:
    verdict = POLICY.classify(tool)
    assert not verdict and "fails closed" in verdict.reason, (tool, verdict)


@pytest.mark.parametrize(("tool", "servers"), UNKNOWN_WITH_SERVER)
def test_unknown_tools_with_server_fail_closed(tool: str, servers: list[str]) -> None:
    assert not POLICY.classify(tool, servers)


def test_server_prefixes() -> None:
    assert server_prefixes(["plugin:a:b", "claude.ai Example Docs", "claude-in-chrome", "x-y"]) == {
        ("plugin", "a", "b"), ("a",), ("b",), ("claude", "ai", "example", "docs"), ("example", "docs"),
        ("claude", "in", "chrome"), ("chrome",), ("x", "y")}


def test_words() -> None:
    assert words("slack_read_channel") == ("slack", "read", "channel")
    assert words("searchJiraIssuesUsingJql") == ("search", "jira", "issues", "using", "jql")
    assert words("ListMcpResourcesTool") == ("list", "mcp", "resources", "tool")
    assert words("getHTTPStatus-v2.x") == ("get", "http", "status", "v2", "x")
    # Multi-word vocabulary matches as a sequence only.
    assert not POLICY.classify("form_input")
    assert not POLICY.classify("get_form_input")
    assert POLICY.classify("get_input_form")  # `form_input` does not occur in order


def test_disabled_policy_allows_everything() -> None:
    off = ReadOnlyPolicy(enabled=False)
    assert all(off.classify(t) for t in [*WRITES, *UNKNOWN])


def test_config_overrides_win_and_deny_beats_allow() -> None:
    policy = ReadOnlyPolicy(allow=("echo", "*_preview", "docs/publish_*", "slack_send_message_draft"),
                            deny=("slack_read_*", "chat/get_secret", "*_preview_secret"))
    assert policy.classify("echo").reason == "allowed by config read_only.allow 'echo'"
    assert policy.classify("render_preview")  # unknown, permitted by a glob
    assert policy.classify("slack_send_message_draft")  # a write word, explicitly permitted
    assert not policy.classify("slack_send_message")
    assert not policy.classify("slack_read_channel", ["slack"])  # a read, explicitly blocked
    assert policy.classify("slack_read_channel", ["slack"]).reason == "blocked by config read_only.deny 'slack_read_*'"
    assert not policy.classify("render_preview_secret")  # both match: deny wins
    # `<server>/<tool>` globs match the key used or the full server name only.
    assert policy.classify("publish_page", ["docs", "claude.ai Docs"])
    assert not policy.classify("publish_page", ["wiki"])
    assert not policy.classify("get_secret", ["chat", "plugin:chat:chat"])
    assert policy.classify("get_secret", ["other"])


def test_policy_from_config_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"read_only": {"allow": ["hi"], "deny": ["get_me"]}}))
    policy = ReadOnlyPolicy.from_config(load_config(path))
    assert policy.classify("hi") and not policy.classify("get_me") and not policy.classify("send")
    assert ReadOnlyPolicy.from_config(None).classify("get_me")
    assert ReadOnlyPolicy.from_config(load_config(path), enabled=False).classify("send")


@pytest.mark.parametrize("entry", ["office", "claude.ai Office", "mail", "off*"])
@pytest.mark.parametrize("names", [["office", "claude.ai Office"], ["mail", "claude.ai Office"], ["claude.ai Office"]])
def test_an_always_read_only_server_is_covered_under_every_name(entry: str, names: list[str]) -> None:
    config = parse_config({"aliases": {"mail": "claude.ai Office"}, "read_only": {"servers": [entry], "allow": ["hi"]}})
    policy = ReadOnlyPolicy.from_config(config, enabled=False)
    assert policy.restricts and policy.source == "read_only.servers in the config"
    assert not policy.classify("send_mail", names) and not policy.classify("mark_as_read", names)
    assert policy.classify("get_me", names) and policy.classify("hi", names)
    assert policy.classify("send_message", ["chat", "plugin:chat:chat"])  # another server keeps its writes
    assert policy.classify("WebFetch")  # so do built-ins


def test_a_clash_slug_covers_the_bare_slug_too() -> None:
    policy = ReadOnlyPolicy.from_config(parse_config({"read_only": {"servers": ["chat-claudeai"]}}), enabled=False)
    assert not policy.classify("send_message", ["chat-claudeai", "claude.ai Chat"])
    assert not policy.classify("send_message", ["claude.ai Chat"])  # the full name does not tell which slug it has
