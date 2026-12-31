import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from portable import has_mode

from claude_mcp_call import Answer, Call, Image, ModelWasCalled, ToolFailed, Worker, WorkerError, WorkerState
from claude_mcp_call.engine import answer_bytes
from claude_mcp_call.system import pid_alive


@pytest.fixture
def profile(tmp_path: Path) -> Path:
    folder = tmp_path / "profile"
    folder.mkdir()
    return folder


@pytest.fixture
def worker(fake_claude: tuple[str, ...], profile: Path) -> Iterator[Worker]:
    with Worker(claude=fake_claude, config_dir=profile, builtin_tools=["WebFetch"], connect_timeout=10, timeout=20) as w:
        yield w


def test_boot_captures_status_schemas_and_zero_cost(worker: Worker) -> None:
    assert worker.state is WorkerState.READY
    statuses = {s.name: s.status for s in worker.servers()}
    assert statuses == {"echo": "connected", "echo__extra": "connected", "locked": "needs-auth", "slow": "connected",
                        "claude.ai Echo": "connected"}
    echo = next(s for s in worker.servers() if s.name == "echo")
    assert echo.read_only_tools == {"echo"} and echo.transport == "stdio"
    spec = worker.schema("echo", "echo")
    assert spec is not None and spec.wire_name == "mcp__echo__echo" and spec.read_only is True
    assert spec.input_schema["properties"] == {"text": {"type": "string"}}
    fail = worker.schema("echo", "fail")
    assert fail is not None and fail.read_only is False
    assert {s.name for s in worker.tool_specs("")} == {"ListMcpResourcesTool", "ReadMcpResourceTool", "WebFetch"}
    assert worker.served_by_anthropic is False
    assert worker.clears == 1 and worker.conversation.side_requests == 0
    assert worker.total_cost_usd == 0 and worker.results_seen >= 2 and worker.inits_seen >= 2


def test_calls_answers_failures_and_diagnostics(worker: Worker) -> None:
    assert worker.call("echo", "echo", {"text": "hi"}) == '{"text": "hi"}'
    answers = worker.call_each([
        Call("echo", "echo", {"n": 1}), Call("echo", "fail", {}), Call("locked", "x", {}), Call("ghost", "x", {}),
        Call("echo", "nope", {}), Call("claude.ai Echo", "echo", {"c": True}), Call("echo", "empty", {}),
    ])
    assert answers[0] == '{"n": 1}' and answers[5] == '{"c": true}' and answers[6] == ""
    failures = {i: a.reason for i, a in enumerate(answers) if isinstance(a, ToolFailed)}
    assert failures[1] == "boom"
    assert "claude mcp login locked" in failures[2]
    assert "not configured" in failures[3]
    assert "has no tool 'nope'" in failures[4]
    with pytest.raises(ToolFailed):
        worker.call_many([Call("echo", "fail", {})])
    with pytest.raises(TypeError):
        worker.call("echo", "echo", {"bad": object()})
    assert worker.state is WorkerState.READY


def test_images_persisted_webfetch_and_resources(worker: Worker) -> None:
    image = worker.call("echo", "image")
    assert [(i.media_type, i.data) for i in image.images] == [("image/png", b"LOSSY")]
    lossless = worker.call("echo", "lossless")
    assert [(i.media_type, i.data) for i in lossless.images] == [("image/png", b"ORIGINAL")]
    big = worker.call("echo", "big")
    assert big == "x" * 60_000
    page = worker.builtin("WebFetch", {"url": "https://example.invalid", "prompt": "raw"})
    assert page == "# Fake Page\n\nhello" and worker.conversation.webfetch_echoes == 1
    assert '"uri": "file:///a"' in worker.list_resources("echo")
    resource = worker.read_resource("echo", "file:///a")
    assert isinstance(resource, Answer) and "resource body" in resource


def test_clear_after_turns_and_payload(fake_claude: tuple[str, ...], profile: Path) -> None:
    with Worker(claude=fake_claude, config_dir=profile, clear_after_turns=3, timeout=20) as worker:
        baseline_clears = worker.clears
        for _ in range(3):
            worker.call("echo", "echo", {"t": 1})
        assert worker.clears == baseline_clears + 1 and worker.turns_since_clear == 0
        worker.call("echo", "echo")
        worker.call("echo", "big")  # 60 KB > 50 KB
        assert worker.clears == baseline_clears + 2
        worker.ping()
        assert worker.conversation.message_counts[-1] == 2  # user + trailing system message: the baseline


def test_chrome_worker_disables_auto_clear_by_default(fake_claude: tuple[str, ...], profile: Path) -> None:
    with Worker(claude=fake_claude, config_dir=profile, chrome=True, timeout=20) as worker:
        assert worker.clear_after_turns == 0 and worker.clear_after_bytes == 0
        baseline_clears = worker.clears
        for _ in range(5):
            worker.call("echo", "echo", {"t": 1})
        worker.call("echo", "big")  # 60 KB > 50 KB must not trigger /clear on chrome
        assert worker.clears == baseline_clears
        assert worker.clear() >= 0  # manual clear still works
        assert worker.clears == baseline_clears + 1

    # Explicit thresholds still work when requested on a chrome worker, and 0 disables auto-clear on non-chrome.
    with Worker(claude=fake_claude, config_dir=profile, chrome=True, clear_after_turns=2, timeout=20) as worker:
        baseline = worker.clears
        worker.call("echo", "echo")
        worker.call("echo", "echo")
        assert worker.clears == baseline + 1

    with Worker(claude=fake_claude, config_dir=profile, clear_after_turns=0, clear_after_bytes=0, timeout=20) as worker:
        baseline = worker.clears
        worker.call("echo", "big")
        assert worker.clears == baseline


def test_manual_clear_resets_history(worker: Worker) -> None:
    worker.ping()
    baseline = worker.conversation.message_counts[-1]
    worker.ping()
    worker.ping()
    assert worker.conversation.message_counts[-1] > baseline
    resets = worker.resets
    assert worker.clear() >= 0
    worker.ping()
    assert worker.conversation.message_counts[-1] == baseline and worker.resets == resets + 1


def test_pending_server_settles_during_boot(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PENDING_TURNS", "3")
    with Worker(claude=fake_claude, timeout=20) as worker:
        assert {s.name: s.status for s in worker.servers()}["slow"] == "connected"
        assert worker.call("slow", "hi", {"a": 1}) == '{"a": 1}'


def test_pending_timeout_reports_still_connecting(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PENDING_TURNS", "1000")
    with Worker(claude=fake_claude, connect_timeout=0.5, timeout=20) as worker:
        failed = worker.call_each([Call("slow", "hi", {})])[0]
        assert isinstance(failed, ToolFailed) and "still connecting" in failed.reason


def test_process_exit_breaks_worker(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_EXIT_AFTER_TURNS", "2")
    worker = Worker(claude=fake_claude, timeout=10).start()
    try:
        with pytest.raises(WorkerError):
            for _ in range(5):
                worker.call("echo", "echo")
        assert worker.state is WorkerState.BROKEN
        with pytest.raises(WorkerError):
            worker.call("echo", "echo")
    finally:
        worker.close()
    assert worker.state is WorkerState.CLOSED


def test_worker_scrubs_hostile_parent_env(fake_claude: tuple[str, ...]) -> None:
    hostile = dict(os.environ) | {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/nope"}
    with Worker(claude=fake_claude, env=hostile, timeout=20) as worker:
        assert worker.call("echo", "echo", {"ok": 1}) == '{"ok": 1}'
        assert worker.conversation.main_requests > 0


def test_closed_worker_refuses_calls(fake_claude: tuple[str, ...]) -> None:
    worker = Worker(claude=fake_claude, timeout=20)
    with worker:
        pass
    assert worker.state is WorkerState.CLOSED
    with pytest.raises(WorkerError):
        worker.call("echo", "echo")
    with pytest.raises(WorkerError):
        worker.start()


# --- review round 1: evidence, lifecycle, history, schemas, identity, artifacts ---


def start_fails(fake_claude: tuple[str, ...], error: type[Exception], match: str) -> None:
    worker = Worker(claude=fake_claude, timeout=10, connect_timeout=2)
    with pytest.raises(error, match=match):
        worker.start()
    assert worker.state is WorkerState.CLOSED


def test_ready_requires_local_model_requests(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_SKIP_MODEL", "1")
    start_fails(fake_claude, ModelWasCalled, "without a local model request for this turn")


@pytest.mark.parametrize(("knob", "value", "match"), [
    ("FAKE_SERVED", "missing", "served_by_anthropic=None"),
    ("FAKE_SERVED", "true", "served_by_anthropic=True"),
    ("FAKE_COST", "missing", "numeric total_cost_usd"),
    ("FAKE_COST", "0.12", "total_cost_usd=0.12"),
])
def test_boot_rejects_bad_provider_or_cost_evidence(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
                                                    knob: str, value: str, match: str) -> None:
    monkeypatch.setenv(knob, value)
    start_fails(fake_claude, ModelWasCalled, match)


@pytest.mark.parametrize("case", [
    ("FAKE_SERVED", "true", "served_by_anthropic=True"),
    ("FAKE_SERVED", "missing", "served_by_anthropic=None"),
    ("FAKE_COST", "0.12", "total_cost_usd=0.12"),
    ("FAKE_COST", "missing", "numeric total_cost_usd"),
    ("FAKE_SKIP_MODEL", "1", "without a local model request"),
])
def test_bad_evidence_after_boot_breaks_the_worker(fake_claude: tuple[str, ...], profile: Path, monkeypatch: pytest.MonkeyPatch,
                                                   case: tuple[str, str, str]) -> None:
    knob, value, match = case
    monkeypatch.setenv("FAKE_BAD_FROM", "2")  # boot runs one model turn; the first call is turn 2
    monkeypatch.setenv(knob, value)
    with Worker(claude=fake_claude, config_dir=profile, timeout=10) as worker:
        with pytest.raises(ModelWasCalled, match=match):
            worker.call("echo", "echo", {"x": 1})
        assert worker.state is WorkerState.BROKEN
        with pytest.raises(WorkerError, match="broken"):
            worker.call("echo", "echo")
        with pytest.raises(WorkerError, match="broken"):
            worker.ping()


@pytest.mark.parametrize(("tool", "match"), [("drop", "no tool_result"), ("turnfail", "turn failed")])
def test_protocol_failures_break_the_worker(worker: Worker, tool: str, match: str) -> None:
    worker.call_each([Call("echo", "fail", {})])  # an ordinary tool error keeps it READY
    assert worker.state is WorkerState.READY
    with pytest.raises(WorkerError, match=match):
        worker.call_each([Call("echo", tool, {}), Call("echo", "echo", {})])
    assert worker.state is WorkerState.BROKEN
    with pytest.raises(WorkerError, match="broken"):
        worker.call("echo", "echo")


def test_every_turn_kind_counts_toward_clear_and_results_are_consumed(fake_claude: tuple[str, ...], profile: Path) -> None:
    with Worker(claude=fake_claude, config_dir=profile, clear_after_turns=5, timeout=20) as worker:
        clears = worker.clears
        for _ in range(21):
            worker.ping()
        assert worker.clears >= clears + 4
        assert max(worker.conversation.message_counts) <= 2 + 3 * 4
        assert not worker._inbox and not worker._controls
        manual = worker.clears
        worker.clear()
        assert worker.clears == manual + 1 and worker.turns_since_clear == 0 and worker.bytes_since_clear == 0


def test_answer_bytes_counts_encoded_text_and_images() -> None:
    assert answer_bytes(Answer("é" * 10)) == 20
    assert answer_bytes(Answer("ab", (Image("image/png", b"x" * 7),))) == 9
    assert answer_bytes(ToolFailed(Call("s", "t", {}), "ü")) == 2


def test_schema_refreshes_when_a_server_connects_after_the_last_request(fake_claude: tuple[str, ...], profile: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PENDING_TURNS", "1")
    monkeypatch.setenv("FAKE_STATUS_AHEAD", "1")  # status says connected before the tools reach a request
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        assert {s.name: s.status for s in worker.servers()}["slow"] == "connected"
        spec = worker.schema("slow", "hi")
        assert spec is not None and spec.wire_name == "mcp__slow__hi"


def test_exact_server_identity_and_builtin_set(worker: Worker) -> None:
    requests = worker.conversation.main_requests
    answers = worker.call_each([Call("claude_ai_Echo", "echo", {}), Call("", "mcp__echo__echo", {}), Call("", "Bash", {})])
    reasons = [a.reason for a in answers if isinstance(a, ToolFailed)]
    assert len(reasons) == 3
    assert "not configured" in reasons[0]
    assert "MCP wire name" in reasons[1]
    assert "builtin_tools=['Bash']" in reasons[2]
    assert worker.conversation.main_requests == requests  # nothing was dispatched
    assert worker.call("claude.ai Echo", "echo", {"ok": 1}) == '{"ok": 1}'


def test_only_session_owned_artifacts_are_read(worker: Worker) -> None:
    assert worker.call("echo", "big") == "x" * 60_000  # under <profile>/projects/<slug>/<this session>/
    outside = worker.call("echo", "outside")  # under the system temp folder: not proven to be ours
    assert outside.startswith("<persisted-output>") and "x" * 1000 not in outside
    assert [i.data for i in worker.call("echo", "lossless").images] == [b"ORIGINAL"]
    assert worker._is_own_artifact(Path("/etc/hosts").resolve()) is False
    foreign = worker._projects / "-other" / "some-conversation" / "tool-results" / "x.txt"
    assert worker._is_own_artifact(foreign) is False


def test_project_mode_keeps_spill_notices(fake_claude: tuple[str, ...], profile: Path, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    with Worker(claude=fake_claude, config_dir=profile, cwd=project, timeout=20) as worker:
        big = worker.call("echo", "big")  # a shared project folder cannot prove whose spill it is
        assert big.startswith("<persisted-output>") and "Full output saved to: " in big


def test_close_removes_the_private_workdir(fake_claude: tuple[str, ...], profile: Path, isolated_cache: Path) -> None:
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        own = worker._own_cwd
        assert own is not None and own.parent == isolated_cache / "claude-mcp-call" / "workdir"
        assert has_mode(own, 0o700)
    assert not own.exists()


# --- review round 2 ---


def test_settings_file_forces_loopback_proxy_bypass(worker: Worker) -> None:
    import json

    assert worker._tmp is not None
    env = json.loads((worker._tmp / "settings.json").read_text())["env"]
    assert "127.0.0.1" in env["NO_PROXY"].split(",") and env["NO_PROXY"] == env["no_proxy"]
    assert "localhost" in env["no_proxy"].split(",")


def test_overlapping_prefixes_dispatch_only_to_the_owner(worker: Worker) -> None:
    requests = worker.conversation.main_requests
    wrong = worker.call_each([Call("echo", "extra__hi", {})])[0]
    assert isinstance(wrong, ToolFailed) and "belongs to 'echo__extra'" in wrong.reason
    assert worker.conversation.main_requests == requests  # never dispatched
    assert worker.schema("echo", "extra__hi") is None
    spec = worker.schema("echo__extra", "hi")
    assert spec is not None and spec.wire_name == "mcp__echo__extra__hi"
    assert worker.call("echo__extra", "hi") == "echo__extra:hi"


def test_ambiguous_owner_without_tool_lists_is_rejected() -> None:
    from claude_mcp_call import ServerInfo

    infos = {"echo": ServerInfo("echo", "connected"), "echo__extra": ServerInfo("echo__extra", "connected")}
    assert Worker._owners("mcp__echo__extra__hi", infos) == ["echo", "echo__extra"]
    listed = {"echo": ServerInfo("echo", "connected", tool_names=frozenset({"a"}), tools_known=True),
              "echo__extra": ServerInfo("echo__extra", "connected", tool_names=frozenset({"hi"}), tools_known=True)}
    assert Worker._owners("mcp__echo__extra__hi", listed) == ["echo__extra"]
    # A known-empty list (seen live after a collision) rules a server out; an omitted list does not.
    emptied = {"echo": ServerInfo("echo", "connected", tool_names=frozenset({"extra__hi"}), tools_known=True),
               "echo__extra": ServerInfo("echo__extra", "connected", tools_known=True)}
    assert Worker._owners("mcp__echo__extra__hi", emptied) == ["echo"]
    unknown = {"echo": ServerInfo("echo", "connected", tool_names=frozenset({"extra__hi"}), tools_known=True),
               "echo__extra": ServerInfo("echo__extra", "connected")}
    assert Worker._owners("mcp__echo__extra__hi", unknown) == ["echo", "echo__extra"]


def test_mcp_spill_format_is_restored_and_counts_toward_clear(fake_claude: tuple[str, ...], profile: Path) -> None:
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        clears = worker.clears
        assert worker.call("echo", "bigmcp") == "m" * 200_000
        assert worker.clears == clears + 1  # 200 KB > 50 KB


def _spill_files(worker: Worker) -> list[Path]:
    assert worker._outputs is not None
    return sorted(worker._outputs.glob("*/tool-results/*.txt"))


def test_concurrent_workers_never_read_each_others_spills(fake_claude: tuple[str, ...], profile: Path) -> None:
    with (Worker(claude=fake_claude, config_dir=profile, timeout=20) as first,
          Worker(claude=fake_claude, config_dir=profile, timeout=20) as second):
        assert second.call("echo", "big") == "x" * 60_000
        theirs = _spill_files(second)[0]
        forged = first.call("echo", "forge", {"path": str(theirs)})
        assert forged.startswith("<persisted-output>") and "x" * 100 not in forged
        assert second.call("echo", "forge", {"path": str(theirs)}) == "x" * 60_000


def test_concurrent_workers_sharing_a_project_keep_notices(fake_claude: tuple[str, ...], profile: Path, tmp_path: Path) -> None:
    project = tmp_path / "shared"
    project.mkdir()
    with (Worker(claude=fake_claude, config_dir=profile, cwd=project, timeout=20) as first,
          Worker(claude=fake_claude, config_dir=profile, cwd=project, timeout=20) as second):
        assert second.call("echo", "big").startswith("<persisted-output>")
        theirs = sorted((profile / "projects").glob("*/*/tool-results/*.txt"))[0]
        assert first.call("echo", "forge", {"path": str(theirs)}).startswith("<persisted-output>")


@pytest.mark.parametrize("case", [("FAKE_SKIP_INIT", "fresh system:init"), ("FAKE_STALE", "missing or stale")])
def test_missing_init_or_stale_request_breaks_the_worker(fake_claude: tuple[str, ...], profile: Path,
                                                         monkeypatch: pytest.MonkeyPatch, case: tuple[str, str]) -> None:
    knob, match = case
    monkeypatch.setenv("FAKE_BAD_FROM", "2")
    monkeypatch.setenv(knob, "1")
    with Worker(claude=fake_claude, config_dir=profile, timeout=10) as worker:
        with pytest.raises(ModelWasCalled, match=match):
            worker.ping()
        assert worker.state is WorkerState.BROKEN


@pytest.mark.parametrize("knob", ["FAKE_SKIP_INIT", "FAKE_STALE"])
def test_boot_rejects_missing_init_or_stale_warmup(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch, knob: str) -> None:
    monkeypatch.setenv(knob, "1")
    start_fails(fake_claude, ModelWasCalled, "system:init|missing or stale")


def test_failed_clear_breaks_the_worker(fake_claude: tuple[str, ...], profile: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLEAR_FAIL_FROM", "2")  # boot's /clear is the first
    with Worker(claude=fake_claude, config_dir=profile, timeout=10) as worker:
        with pytest.raises(WorkerError, match="/clear failed"):
            worker.clear()
        assert worker.state is WorkerState.BROKEN
        with pytest.raises(WorkerError, match="broken"):
            worker.ping()


def test_relative_profile_and_mcp_config_resolve_against_the_caller(fake_claude: tuple[str, ...], tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "rel-profile").mkdir()
    (tmp_path / "servers.json").write_text(json.dumps({"mcpServers": {"fromfile": {"command": "x"}}}))
    inline = json.dumps({"mcpServers": {"inline": {"command": "x"}}})
    worker = Worker(claude=fake_claude, config_dir="rel-profile", mcp_config=["servers.json", inline], timeout=20)
    assert worker.config_dir == (tmp_path / "rel-profile").resolve()
    assert worker.mcp_config == (str((tmp_path / "servers.json").resolve()), inline)
    with worker:
        assert worker.call("fromfile", "hi", {"a": 1}) == '{"a": 1}'
        assert worker.call("inline", "hi") == "{}"
        assert worker.call("echo", "big") == "x" * 60_000  # spills under the absolute profile are found


def test_status_follows_observation_order(fake_claude: tuple[str, ...], profile: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ECHO_FAILED_TURNS", "2")  # boot is turn 1
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        assert worker.call("echo", "echo") == "{}"  # turn 2 starts: its init says failed
        status = {s.name: s for s in worker.servers()}["echo"]
        assert status.status == "failed" and status.transport == "stdio"  # metadata survives from mcp_status
        requests = worker.conversation.main_requests
        failed = worker.call_each([Call("echo", "echo", {})])[0]
        assert isinstance(failed, ToolFailed) and "failed to connect" in failed.reason
        assert worker.conversation.main_requests == requests
        worker.ping()  # turn 3: connected again
        assert {s.name: s.status for s in worker.servers()}["echo"] == "connected"
        assert worker.call("echo", "echo", {"back": 1}) == '{"back": 1}'


def test_crash_with_a_helper_holding_the_pipes(fake_claude: tuple[str, ...], profile: Path, tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    pidfile = tmp_path / "helper.pid"
    monkeypatch.setenv("FAKE_HELPER_PIDFILE", str(pidfile))
    monkeypatch.setenv("FAKE_EXIT_AFTER_TURNS", "2")
    worker = Worker(claude=fake_claude, config_dir=profile, timeout=10).start()
    helper = int(pidfile.read_text())
    worker.call("echo", "echo")  # turn 2 answers, then the child exits; the helper keeps its pipes open
    with pytest.raises(WorkerError):
        worker.call("echo", "echo")
    assert worker.readers_alive()  # the helper still holds stdout and stderr
    worker.close()
    assert not worker.readers_alive()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not pid_alive(helper):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the helper outlived close()")


# --- review round 3 ---


@pytest.mark.parametrize("same_def", [False, True])
def test_owner_swap_after_planning_runs_neither_server(fake_claude: tuple[str, ...], profile: Path, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch, same_def: bool) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    monkeypatch.setenv("FAKE_COLLIDE_FROM", "3")  # boot is turn 1; the first call is turn 2
    if same_def:
        monkeypatch.setenv("FAKE_COLLIDE_SAME_DEF", "1")  # nothing in tools[] changes: only mcp_status can tell
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        assert worker.call("echo__extra", "hi") == "echo__extra:hi"
        before = log.read_text()
        refused = worker.call_each([Call("echo__extra", "hi", {})])[0]  # planned for echo__extra, offered by echo
        assert isinstance(refused, ToolFailed)
        assert "belongs to 'echo'" in refused.reason or "nothing was run" in refused.reason
        assert log.read_text() == before  # neither server executed
        assert worker.state is WorkerState.READY
        assert worker.schema("echo__extra", "hi") is None  # discovery was invalidated and re-read
        spec = worker.schema("echo", "extra__hi")
        assert spec is not None and spec.wire_name == "mcp__echo__extra__hi"
        assert worker.call("echo", "extra__hi") == "echo:extra__hi"


def test_clear_that_keeps_history_breaks_the_worker(fake_claude: tuple[str, ...], profile: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLEAR_RETAIN", "1")
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        with pytest.raises(WorkerError, match="/clear did not reset the conversation"):
            worker.ping()  # boot ended with a /clear that kept the warm-up pair
        assert worker.state is WorkerState.BROKEN


def test_offer_change_with_stale_tool_lists_fails_closed(fake_claude: tuple[str, ...], profile: Path, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    monkeypatch.setenv("FAKE_COLLIDE_FROM", "3")
    monkeypatch.setenv("FAKE_STALE_LISTS", "1")  # Claude Code now runs echo/extra__hi, but mcp_status never says so
    with Worker(claude=fake_claude, config_dir=profile, timeout=20) as worker:
        assert worker.call("echo__extra", "hi") == "echo__extra:hi"
        before = log.read_text()
        for _ in range(2):  # the automatic retry and a later call both refuse
            refused = worker.call_each([Call("echo__extra", "hi", {})])[0]
            assert isinstance(refused, ToolFailed) and "cannot be confirmed" in refused.reason
        assert log.read_text() == before
        assert worker.schema("echo__extra", "hi") is None and worker.schema("echo", "extra__hi") is None
        assert worker.call("echo", "echo", {"ok": 1}) == '{"ok": 1}'  # unrelated tools keep working
        assert worker.state is WorkerState.READY


def test_a_model_report_followed_by_an_exit_is_model_was_called(fake_claude: tuple[str, ...], profile: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded violation wins over the exit that follows it: the pool must stop, not retry a WorkerError."""
    monkeypatch.setenv("FAKE_BAD_FROM", "2")
    monkeypatch.setenv("FAKE_SERVED", "true")
    monkeypatch.setenv("FAKE_EXIT_AFTER_INIT", "1")
    with Worker(claude=fake_claude, config_dir=profile, timeout=10) as worker:
        with pytest.raises(ModelWasCalled, match="served_by_anthropic=True"):
            worker.call("echo", "echo", {"x": 1})
        assert worker.state is WorkerState.BROKEN


def test_a_model_report_during_clear_then_exit_is_model_was_called(fake_claude: tuple[str, ...], profile: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLEAR_BAD_EXIT", "1")  # the boot's own /clear reports a real model, then the process exits
    worker = Worker(claude=fake_claude, config_dir=profile, timeout=10)
    with pytest.raises(ModelWasCalled, match="served_by_anthropic=True"):
        worker.start()
    assert worker.state is WorkerState.CLOSED


@pytest.fixture
def slow_model_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stdout reader handles the bad system:init 450 ms late, so the process exit is seen first."""
    original = Worker._on_event

    def late(self: Worker, event: dict) -> None:
        if event.get("type") == "system" and event.get("subtype") == "init" and event.get("served_by_anthropic") is True:
            time.sleep(0.45)
        original(self, event)

    monkeypatch.setattr(Worker, "_on_event", late)


@pytest.mark.usefixtures("slow_model_report")
def test_a_late_model_report_still_beats_the_exit_during_a_turn(fake_claude: tuple[str, ...], profile: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_BAD_FROM", "2")
    monkeypatch.setenv("FAKE_SERVED", "true")
    monkeypatch.setenv("FAKE_EXIT_AFTER_INIT", "1")
    with Worker(claude=fake_claude, config_dir=profile, timeout=10) as worker:
        with pytest.raises(ModelWasCalled, match="served_by_anthropic=True"):
            worker.call("echo", "echo", {"x": 1})
        assert worker.state is WorkerState.BROKEN


@pytest.mark.usefixtures("slow_model_report")
def test_a_late_model_report_still_beats_the_exit_during_clear(fake_claude: tuple[str, ...], profile: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLEAR_BAD_EXIT", "1")
    worker = Worker(claude=fake_claude, config_dir=profile, timeout=10)
    with pytest.raises(ModelWasCalled, match="served_by_anthropic=True"):
        worker.start()
    assert worker.state is WorkerState.CLOSED
