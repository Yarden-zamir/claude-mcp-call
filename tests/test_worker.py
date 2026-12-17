import os
from collections.abc import Iterator

import pytest

from claude_mcp_call import Answer, Call, ToolFailed, Worker, WorkerError, WorkerState


@pytest.fixture
def worker(fake_claude: tuple[str, ...]) -> Iterator[Worker]:
    with Worker(claude=fake_claude, builtin_tools=["WebFetch"], connect_timeout=10, timeout=20) as w:
        yield w


def test_boot_captures_status_schemas_and_zero_cost(worker: Worker) -> None:
    assert worker.state is WorkerState.READY
    statuses = {s.name: s.status for s in worker.servers()}
    assert statuses == {"echo": "connected", "locked": "needs-auth", "slow": "connected", "claude.ai Echo": "connected"}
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
    assert max(worker.costs) == 0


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


def test_clear_after_turns_and_payload(fake_claude: tuple[str, ...]) -> None:
    with Worker(claude=fake_claude, clear_after_turns=3, timeout=20) as worker:
        baseline_clears = worker.clears
        for _ in range(3):
            worker.call("echo", "echo", {"t": 1})
        assert worker.clears == baseline_clears + 1 and worker.turns_since_clear == 0
        worker.call("echo", "echo")
        worker.call("echo", "big")  # 60 KB > 50 KB
        assert worker.clears == baseline_clears + 2
        worker.ping()
        assert worker.conversation.message_counts[-1] == 2  # user + trailing system message: the baseline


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
