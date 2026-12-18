import os

import pytest

from claude_mcp_call import Call, VerifyFailed, verify
from claude_mcp_call.verify import main


def test_verify_offline_with_fake_claude(fake_claude: tuple[str, ...]) -> None:
    lines: list[str] = []
    report = verify(Call("echo", "echo", {"x": 1}), claude=fake_claude, say=lines.append, connect_timeout=5)
    assert [line.split()[0] for line in report.checks] == ["1.", "2.", "3.", "4.", "ok:"]
    assert "served_by_anthropic=false, 0 trap requests" in report.checks[1]
    assert "messages[] 2 (first request) -> " in report.checks[2] and "-> 2 in" in report.checks[2]
    assert "no earlier turn left" in report.checks[2]
    assert "still connected after /clear" in report.checks[2] and "reconnect" not in report.checks[2]
    assert "results all reported total_cost_usd=0" in report.checks[4]
    assert report.timings["probe_seconds"] >= 0
    assert lines == report.checks


def test_verify_fails_when_claude_ignores_the_trap(fake_claude: tuple[str, ...], tmp_path: os.PathLike[str]) -> None:
    silent = (*fake_claude[:-1], os.devnull)  # runs nothing: no model request ever reaches the trap
    with pytest.raises(VerifyFailed, match="ignores ANTHROPIC_BASE_URL"):
        verify(claude=silent, say=lambda _: None)


def test_main_rejects_half_a_probe() -> None:
    with pytest.raises(SystemExit):
        main(["--verify", "server-only"])


def test_trap_counts_only_post_v1_messages() -> None:
    import urllib.error
    import urllib.request

    from claude_mcp_call.verify import _Trap

    trap = _Trap()
    try:
        for path, method in (("/v1/messages/count_tokens", "POST"), ("/v1/messages", "GET"), ("/v1/messagesx", "POST"),
                             ("/v1/messages?beta=true", "POST")):
            req = urllib.request.Request(trap.url + path, data=b"{}" if method == "POST" else None, method=method)
            with pytest.raises(urllib.error.HTTPError):
                urllib.request.urlopen(req, timeout=5)
        assert len(trap.hits) == 4
        assert trap.model_hits() == ["POST /v1/messages?beta=true"]
    finally:
        trap.close()


def test_verify_fails_on_cost_evidence(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_mcp_call import ModelWasCalled

    monkeypatch.setenv("FAKE_COST", "missing")
    with pytest.raises(ModelWasCalled, match="numeric total_cost_usd"):
        verify(claude=fake_claude, say=lambda _: None, connect_timeout=2)


@pytest.mark.parametrize("case", [("FAKE_SKIP_INIT", "1", "system:init"), ("FAKE_CLEAR_FAIL_FROM", "2", "/clear failed")])
def test_verify_fails_on_missing_init_or_failed_clear(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch,
                                                      case: tuple[str, str, str]) -> None:
    from claude_mcp_call import ModelWasCalled, WorkerError

    knob, value, match = case
    monkeypatch.setenv(knob, value)
    with pytest.raises((ModelWasCalled, WorkerError), match=match):
        verify(claude=fake_claude, say=lambda _: None, connect_timeout=2)


def test_verify_resolves_a_relative_profile(fake_claude: tuple[str, ...], tmp_path: os.PathLike[str],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    monkeypatch.chdir(tmp_path)
    (Path(tmp_path) / "rel").mkdir()
    report = verify(Call("echo", "big", {}), config_dir="rel", claude=fake_claude, say=lambda _: None, connect_timeout=2)
    assert "60000 chars" in report.checks[3]


def test_verify_rejects_a_clear_that_keeps_the_last_pair(fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from claude_mcp_call import WorkerError

    monkeypatch.setenv("FAKE_CLEAR_RETAIN", "1")
    with pytest.raises((VerifyFailed, WorkerError), match="did not reset"):
        verify(claude=fake_claude, say=lambda _: None, connect_timeout=2)


def test_trap_check_ends_helpers_of_the_prompt(fake_claude: tuple[str, ...], tmp_path: os.PathLike[str],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from pathlib import Path

    from claude_mcp_call.verify import VerifyReport, _check_trap, _Trap

    pidfile = Path(tmp_path) / "trap-helper.pid"
    monkeypatch.setenv("FAKE_TRAP_HELPER_PIDFILE", str(pidfile))
    trap = _Trap()
    try:
        _check_trap(trap, None, fake_claude, lambda _: None, VerifyReport())
    finally:
        trap.close()
    helper = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the trap prompt's helper outlived the check")
