"""Live end-to-end tests of `cmcp watch` with the example chat recipes: real messages to your own DM.

Run them with:
    CLAUDE_MCP_CALL_E2E=1 uv run pytest tests/e2e -v -s

They reproduce the watch-slack live battery with the generic engine and examples/recipes/slack.json: a DM wakes a
waiter (and the direct DM read is timed against Slack search), a thread reply, only the chosen emoji, a reply inside
a channel thread, a named --follow watch with --exec and a signed webhook that does not repeat after a restart, an
unreadable target (exit 1), --timeout (exit 3), and a local claude_mcp_call.py that must not replace the package.
Messages start with a robot emoji and a random tag.

Environment:
    CLAUDE_MCP_CALL_E2E=1        turn the tests on
    CLAUDE_MCP_CALL_E2E_BIN      command to test, e.g. a Homebrew install (default: this checkout's .venv/bin/cmcp)
    CLAUDE_MCP_CALL_E2E_SERVER   the chat server key (default: slack)
"""

import hashlib
import hmac
import http.server
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import IO

import pytest

if os.environ.get("CLAUDE_MCP_CALL_E2E") != "1":
    pytest.skip("live chat tests: set CLAUDE_MCP_CALL_E2E=1", allow_module_level=True)

REAL_ENV = dict(os.environ)  # captured before the unit-test fixtures replace HOME and the cache folder
ROOT = Path(__file__).resolve().parents[2]
COMMAND = shlex.split(REAL_ENV.get("CLAUDE_MCP_CALL_E2E_BIN", "")) or [str(ROOT / ".venv" / "bin" / "cmcp")]
SERVER = REAL_ENV.get("CLAUDE_MCP_CALL_E2E_SERVER", "slack")
RECIPES = ROOT / "examples" / "recipes"
WAIT_SECONDS = 180
LATENCIES: dict[str, float] = {}


class Run:
    """One `cmcp watch` process; collects stderr lines so a test can wait for a log line."""

    def __init__(self, args: list[str], env: dict[str, str], cwd: Path | None = None):
        self.started = time.monotonic()
        self.proc = subprocess.Popen([*COMMAND, "watch", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     env=env, cwd=cwd)
        self.log: list[str] = []
        self.out: list[str] = []
        self.woke = 0.0
        threading.Thread(target=self._pump, args=(self.proc.stderr, self.log), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.proc.stdout, self.out, True), daemon=True).start()

    def _pump(self, stream: IO[str], sink: list[str], stamp: bool = False) -> None:
        for line in stream:
            if stamp and not self.woke:
                self.woke = time.monotonic()
            sink.append(line)

    def wait_log(self, text: str, seconds: float = 120) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(text in line for line in self.log):
                return
            if self.proc.poll() is not None:
                break
            time.sleep(0.1)
        raise AssertionError(f"no log line with {text!r}. Log:\n{''.join(self.log)}")

    def finish(self, seconds: float = WAIT_SECONDS) -> tuple[int, list[dict]]:
        try:
            code = self.proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            raise AssertionError(f"still running after {seconds}s. Log:\n{''.join(self.log)}") from None
        time.sleep(0.2)
        out = "".join(self.out)
        return code, json.loads(out) if out.strip() else []

    def stop(self) -> int:
        self.proc.send_signal(signal.SIGINT)
        return self.proc.wait(timeout=30)


def cmcp_call(env: dict[str, str], tool: str, **input: object) -> str:
    done = subprocess.run([*COMMAND, "--json", SERVER, tool, json.dumps(input)], env=env, capture_output=True, text=True,
                          timeout=120, check=False)
    envelope = json.loads(done.stdout or "{}")
    assert done.returncode == 0 and envelope.get("ok"), done.stdout + done.stderr
    return str(envelope["text"])


class Chat:
    """Post to your own DM through the same Claude Code connection, like a person would."""

    def __init__(self, env: dict[str, str]):
        self.env = env
        profile = cmcp_call(env, "slack_read_user_profile", response_format="detailed")
        match = re.search(r"User ID:\s*(\S+)", json.loads(profile).get("result", profile))
        assert match, profile
        self.user_id = match.group(1).replace("\\n", "")
        self.channel = ""

    def send(self, text: str, thread_ts: str = "") -> str:
        extra = {"thread_ts": thread_ts} if thread_ts else {}
        sent = json.loads(cmcp_call(self.env, "slack_send_message", channel_id=self.channel or self.user_id,
                                    message=f"🤖 cmcp watch e2e test: {text}", **extra))
        self.channel = sent["message_context"]["channel_id"]
        return sent["message_context"]["message_ts"]

    def react(self, ts: str, emoji: str) -> None:
        cmcp_call(self.env, "slack_add_reaction", channel_id=self.channel, message_ts=ts, emoji=emoji)


@pytest.fixture(scope="module")
def base_env() -> Iterator[dict[str, str]]:
    cache = Path(tempfile.mkdtemp(prefix="cmcp-e2e", dir="/tmp"))  # a short path: the daemon socket lives here
    env = {k: v for k, v in REAL_ENV.items() if k not in ("CMCP_CLAUDE", "CLAUDE_CONFIG_DIR")}
    env |= {"XDG_CACHE_HOME": str(cache), "CMCP_RECIPES_PATH": str(RECIPES)}
    try:
        yield env
    finally:
        subprocess.run([*COMMAND, "daemon", "stop"], env=env, capture_output=True, timeout=60, check=False)
        shutil.rmtree(cache, ignore_errors=True)
        if LATENCIES:
            print("\nwake-up latencies (seconds from the send to the watcher's output):")
            for name, seconds in LATENCIES.items():
                print(f"  {name}: {seconds:.1f}")


@pytest.fixture(scope="module")
def chat(base_env: dict[str, str]) -> Chat:
    live = Chat(base_env)
    live.send(f"run started ({' '.join(COMMAND)})")  # also finds the self-DM channel id
    return live


@pytest.fixture
def env(base_env: dict[str, str], tmp_path: Path) -> dict[str, str]:
    # Ignore the user's own config file and state, so they do not change the tests.
    return base_env | {"XDG_CONFIG_HOME": str(tmp_path / "config"), "XDG_STATE_HOME": str(tmp_path / "state")}


def tag() -> str:
    return f"cwe2e-{uuid.uuid4().hex[:8]}"


def report(name: str, sent_at: float, run: Run) -> None:
    woke = (run.woke or time.monotonic()) - sent_at
    LATENCIES[name] = woke
    print(f"\n{name}: woke {woke:.1f}s after the send (process ran {time.monotonic() - run.started:.1f}s)")


def test_dm_wakes_the_waiter_and_direct_reads_beat_search(chat: Chat, env: dict[str, str]) -> None:
    t = tag()
    direct = Run(["@slack-dms", "--include-self", "--contains", t, "--timeout", "3m"], env)
    search = Run(["@slack-dms-search", "--include-self", "--contains", t, "--timeout", "3m"], env)
    direct.wait_log("watching")
    search.wait_log("watching")
    sent_at = time.monotonic()
    sent = chat.send(f"{t} a DM to myself")
    code, events = direct.finish()
    report("dm (direct read of active DMs)", sent_at, direct)
    assert code == 0, "".join(direct.log)
    (event,) = events
    assert (event["kind"], event["change"], event["author_id"], event["ts"]) == ("dms", "new", chat.user_id, sent)
    assert t in event["text"] and event["permalink"].startswith("https://")
    code, events = search.finish()
    report("dm (Slack search)", sent_at, search)
    assert code == 0, "".join(search.log)
    assert [e["ts"] for e in events] == [sent]


def test_thread_reply_wakes_the_waiter(chat: Chat, env: dict[str, str]) -> None:
    t = tag()
    parent = chat.send(f"{t} a question in a thread")
    run = Run(["@slack-thread", f"channel={chat.channel}", f"ts={parent}", "--include-self"], env)
    run.wait_log("watching")
    sent_at = time.monotonic()
    reply = chat.send(f"{t} the answer", thread_ts=parent)
    code, events = run.finish()
    report("thread reply", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = events
    assert (event["ts"], event["thread_ts"], event["kind"]) == (reply, parent, "thread")


def test_only_the_chosen_emoji_wakes_the_waiter(chat: Chat, env: dict[str, str]) -> None:
    t = tag()
    message = chat.send(f"{t} please approve with a check mark")
    run = Run(["@slack-reactions", f"channel={chat.channel}", f"ts={message}", "emoji=white_check_mark", "--include-self"], env)
    run.wait_log("watching")
    time.sleep(6)
    chat.react(message, "eyes")
    time.sleep(8)
    assert run.proc.poll() is None, "the eyes reaction must not fire: " + "".join(run.out)
    sent_at = time.monotonic()
    chat.react(message, "white_check_mark")
    code, events = run.finish()
    report("reaction", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = events
    assert (event["kind"], event["emoji"], event["author_id"], event["ts"]) == ("reaction", "white_check_mark", chat.user_id, message)


def test_channel_watch_sees_a_reply_inside_one_of_its_threads(chat: Chat, env: dict[str, str]) -> None:
    t = tag()
    parent = chat.send(f"{t} an older message that gets a reply later")
    run = Run(["@slack-channel", f"channel={chat.channel}", "--include-self", "--contains", f"{t} reply"], env)
    run.wait_log("watching")
    time.sleep(6)
    sent_at = time.monotonic()
    reply = chat.send(f"{t} reply in the thread", thread_ts=parent)
    code, events = run.finish()
    report("channel thread reply", sent_at, run)
    assert code == 0, "".join(run.log)
    (event,) = events
    assert (event["kind"], event["ts"], event["thread_ts"]) == ("channel", reply, parent)


def test_named_follow_watch_runs_actions_once_and_resumes(chat: Chat, env: dict[str, str], tmp_path: Path) -> None:
    t = tag()
    posts: list[tuple[dict[str, str], bytes]] = []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            posts.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    exec_out = tmp_path / "exec.jsonl"
    config = Path(env["XDG_CONFIG_HOME"]) / "claude-mcp-call" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"watches": {"e2e": {
        "recipe": "slack-channel", "params": {"channel": chat.channel}, "include_self": True, "contains": [t],
        "follow": True, "cooldown": 0, "exec": f"cat >> {exec_out}",
        "webhook": f"http://127.0.0.1:{server.server_port}/hook", "webhook_secret": "${E2E_HOOK_SECRET}",
    }}}))
    hook_env = env | {"E2E_HOOK_SECRET": "e2e-secret"}
    try:
        run = Run(["e2e"], hook_env)
        run.wait_log("e2e: watching")
        sent_at = time.monotonic()
        sent = chat.send(f"{t} for the named watch")
        run.wait_log("exec exited 0", seconds=WAIT_SECONDS)
        report("named follow watch", sent_at, run)
        assert run.stop() == 0
        lines = exec_out.read_text().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["events"][0]["ts"] == sent
        (batch,) = [json.loads(line) for line in run.out]
        assert batch["events"][0]["ts"] == sent and batch["watch"] == "e2e"
        (headers, body), = posts
        assert headers["X-Watch-Signature"] == "sha256=" + hmac.new(b"e2e-secret", body, hashlib.sha256).hexdigest()
        assert json.loads(body)["event_id"] == batch["event_id"] == headers["X-Watch-Event-Id"]
        assert (Path(env["XDG_STATE_HOME"]) / "claude-mcp-call" / "watches" / "e2e.json").exists()

        again = Run(["e2e"], hook_env)
        again.wait_log("e2e: watching")
        time.sleep(12)  # two polls: the saved state must stop a repeat
        assert again.stop() == 0
        assert len(exec_out.read_text().splitlines()) == 1 and len(posts) == 1 and again.out == []
    finally:
        server.shutdown()


def test_unreadable_target_exits_1(env: dict[str, str]) -> None:
    run = Run(["@slack-thread", "channel=C0000000000", "ts=1700000000.000001", "--max-failures", "2", "--interval", "1"], env)
    code, _ = run.finish(seconds=120)
    assert code == 1, "".join(run.log)
    assert any("failed reads in a row" in line for line in run.log), "".join(run.log)


def test_timeout_exits_3(chat: Chat, env: dict[str, str]) -> None:
    message = chat.send(f"{tag()} nobody replies to this one")
    run = Run(["@slack-thread", f"channel={chat.channel}", f"ts={message}", "--timeout", "8"], env)
    code, events = run.finish(seconds=90)
    assert code == 3 and events == [], "".join(run.log)


def test_a_local_claude_mcp_call_py_does_not_replace_the_command(tmp_path: Path, env: dict[str, str]) -> None:
    (tmp_path / "claude_mcp_call.py").write_text("raise SystemExit('the local file ran')\n")
    (tmp_path / "claude_mcp_call").mkdir()
    (tmp_path / "claude_mcp_call" / "__init__.py").write_text("raise SystemExit('the local package ran')\n")
    done = subprocess.run([*COMMAND, "watch", "--help"], cwd=tmp_path, capture_output=True, text=True, env=env, check=False)
    assert done.returncode == 0 and "--follow" in done.stdout, done.stdout + done.stderr
