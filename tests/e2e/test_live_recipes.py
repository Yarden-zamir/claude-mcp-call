"""Live checks of the Microsoft 365 and Jira example recipes against connected accounts (read-only).

Run them with:
    CLAUDE_MCP_CALL_E2E=1 uv run pytest tests/e2e/test_live_recipes.py -v -s

Each test runs `cmcp watch @<recipe> --initial --once` (it reports what exists now, and never writes) and checks
the extracted events: ids, the fields the recipe promises and, for the calendar, that `days` changes the range.
A recipe whose server is not connected is skipped with the reason; that is a missing account, not a pass.

Environment:
    CLAUDE_MCP_CALL_E2E=1        turn the tests on
    CLAUDE_MCP_CALL_E2E_BIN      command to test (default: this checkout's .venv/bin/cmcp)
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


def initial(env: dict[str, str], tmp_path: Path, recipe: str, *params: str) -> list[dict]:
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


def test_jira_issue_events(base_env: dict[str, str], connected: set[str], tmp_path: Path) -> None:
    need(connected, "atlassian")
    events = initial(base_env, tmp_path, "jira-issues", "jql=updated >= -30d ORDER BY updated DESC")
    for e in events:
        assert e["kind"] == "jira" and e["key"] and e["status"] and "/browse/" in str(e["permalink"])
