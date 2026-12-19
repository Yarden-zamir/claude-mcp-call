"""Live checks of the Microsoft 365 and Jira example recipes against connected accounts (read-only).

Run them with:
    CLAUDE_MCP_CALL_E2E=1 uv run pytest tests/e2e/test_live_recipes.py -v -s

Each test runs `cmcp watch @<recipe> --initial --once` (it reports what exists now, and never writes) and checks
the extracted events: ids, the fields the recipe promises and, for the calendar, that `days` changes the range.
A recipe whose server is not connected is skipped with the reason; that is a missing account, not a pass.

Environment:
    CLAUDE_MCP_CALL_E2E=1        turn the tests on
    CLAUDE_MCP_CALL_E2E_BIN      command to test (default: this checkout's .venv/bin/cmcp)
    CLAUDE_MCP_CALL_E2E_JIRA=1   require the Jira gate (a disconnected Atlassian server fails instead of skipping)
    CLAUDE_MCP_CALL_E2E_JIRA_ISSUE  a known issue key that has comments (KEY-123)
"""

import json
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

if os.environ.get("CLAUDE_MCP_CALL_E2E") != "1":
    pytest.skip("live recipe tests: set CLAUDE_MCP_CALL_E2E=1", allow_module_level=True)

REAL_ENV = dict(os.environ)
ROOT = Path(__file__).resolve().parents[2]
COMMAND = shlex.split(REAL_ENV.get("CLAUDE_MCP_CALL_E2E_BIN", "")) or [str(ROOT / ".venv" / "bin" / "cmcp")]
RECIPES = ROOT / "examples" / "recipes"


@pytest.fixture(scope="module")
def base_env() -> Iterator[dict[str, str]]:
    cache = Path(tempfile.mkdtemp(prefix="cmcp-e2r", dir="/tmp"))
    env = {k: v for k, v in REAL_ENV.items() if k not in ("CMCP_CLAUDE", "CLAUDE_CONFIG_DIR")}
    env |= {"XDG_CACHE_HOME": str(cache), "CMCP_RECIPES_PATH": str(RECIPES)}
    try:
        yield env
    finally:
        subprocess.run([*COMMAND, "daemon", "stop"], env=env, capture_output=True, timeout=60, check=False)
        shutil.rmtree(cache, ignore_errors=True)


@pytest.fixture(scope="module")
def connected(base_env: dict[str, str]) -> set[str]:
    done = subprocess.run([*COMMAND, "--json", "ls"], env=base_env, capture_output=True, text=True, timeout=180, check=False)
    rows = json.loads(done.stdout or "[]")
    return {str(r["slug"]) for r in rows if r.get("status") == "connected"}


# Watches run only positive reads; these search tools need an explicit allow, as the recipe files say.
READ_ALLOW = ["outlook_email_search", "outlook_calendar_search", "chat_message_search"]


def initial(env: dict[str, str], tmp_path: Path, recipe: str, *params: str) -> list[dict]:
    config = tmp_path / "config" / "claude-mcp-call" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"read_only": {"allow": READ_ALLOW}}))
    done = subprocess.run([*COMMAND, "watch", f"@{recipe}", *params, "--initial", "--once", "--state", str(tmp_path / "s.json")],
                          env=env | {"XDG_CONFIG_HOME": str(tmp_path / "config")}, capture_output=True, text=True,
                          timeout=180, check=False)
    assert done.returncode == 0, done.stderr
    events = json.loads(done.stdout)
    print(f"\n@{recipe} {' '.join(params)}: {len(events)} event(s)")
    return events


def need(connected: set[str], server: str) -> None:
    if server not in connected:
        pytest.skip(f"{server} is not connected in Claude Code here (connected: {', '.join(sorted(connected))})")


def test_m365_mail_events(base_env: dict[str, str], connected: set[str], tmp_path: Path) -> None:
    need(connected, "microsoft-365")
    events = initial(base_env, tmp_path, "m365-mail", "days=7")
    assert events, "no mail in the last 7 days to check the extraction against"
    for e in events:
        assert e["kind"] == "mail" and e["key"] == e["id"] and e["change"] == "new"
        assert isinstance(e["subject"], str) and "text" in e and "author_email" in e
        assert str(e["permalink"]).startswith("https://")


def test_m365_calendar_range_follows_days_and_events_carry_times(base_env: dict[str, str], connected: set[str],
                                                                 tmp_path: Path) -> None:
    need(connected, "microsoft-365")
    one = initial(base_env, tmp_path / "one", "m365-calendar", "days=1")
    week = initial(base_env, tmp_path / "week", "m365-calendar", "days=14")
    assert week, "no calendar events in the next 14 days to check the extraction against"
    assert {e["key"] for e in one} <= {e["key"] for e in week} and len(week) >= len(one)
    for e in week:
        assert e["kind"] == "calendar" and e["start_time"] and e["end_time"] and isinstance(e["text"], str)


def test_m365_teams_events(base_env: dict[str, str], connected: set[str], tmp_path: Path) -> None:
    need(connected, "microsoft-365")
    events = initial(base_env, tmp_path, "m365-teams", "days=30")
    for e in events:
        assert e["kind"] == "teams" and e["key"] == e["id"] and "text" in e and "author" in e


JIRA_REQUIRED = REAL_ENV.get("CLAUDE_MCP_CALL_E2E_JIRA") == "1"
JIRA_ISSUE = REAL_ENV.get("CLAUDE_MCP_CALL_E2E_JIRA_ISSUE", "")  # a known issue that has comments


def need_jira(connected: set[str]) -> None:
    """With CLAUDE_MCP_CALL_E2E_JIRA=1 the Jira gate is required: a disconnected server fails instead of skipping."""
    if JIRA_REQUIRED:
        assert "atlassian" in connected, f"the Jira gate needs the Atlassian server connected (connected: {sorted(connected)})"
        assert JIRA_ISSUE, "set CLAUDE_MCP_CALL_E2E_JIRA_ISSUE to a known issue key that has comments"
        return
    need(connected, "atlassian")
    if not JIRA_ISSUE:
        pytest.skip("set CLAUDE_MCP_CALL_E2E_JIRA_ISSUE to a known issue key with comments")


def test_jira_issue_events(base_env: dict[str, str], connected: set[str], tmp_path: Path) -> None:
    need_jira(connected)
    events = initial(base_env, tmp_path, "jira-issues", f"jql=key = {JIRA_ISSUE}")
    assert [e["key"] for e in events] == [JIRA_ISSUE]
    (event,) = events
    assert event["kind"] == "jira" and event["status"] and event["text"]
    assert str(event["permalink"]).endswith(f"/browse/{JIRA_ISSUE}") and str(event["permalink"]).startswith("https://")


def test_jira_comment_events(base_env: dict[str, str], connected: set[str], tmp_path: Path) -> None:
    need_jira(connected)
    events = initial(base_env, tmp_path, "jira-comments", f"jql=key = {JIRA_ISSUE}")
    comments = [e for e in events if e["kind"] == "jira-comment"]
    assert comments, f"no comments read for {JIRA_ISSUE}: {events}"
    for e in comments:
        assert e["issue_key"] == JIRA_ISSUE and str(e["key"]).startswith(f"{JIRA_ISSUE}:") and e["text"] and e["author"]
        assert str(e["permalink"]).endswith(f"/browse/{JIRA_ISSUE}")
    assert len({e["key"] for e in comments}) == len(comments)  # one event per comment
