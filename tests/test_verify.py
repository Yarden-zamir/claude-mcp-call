import os

import pytest

from claude_mcp_call import Call, VerifyFailed, verify
from claude_mcp_call.verify import main


def test_verify_offline_with_fake_claude(fake_claude: tuple[str, ...]) -> None:
    lines: list[str] = []
    report = verify(Call("echo", "echo", {"x": 1}), claude=fake_claude, say=lines.append, connect_timeout=5)
    assert [line.split()[0] for line in report.checks] == ["1.", "2.", "3.", "4.", "ok:"]
    assert "served_by_anthropic=false, 0 trap requests" in report.checks[1]
    assert "messages[] 2 -> " in report.checks[2] and "-> 2 in" in report.checks[2]
    assert report.timings["probe_seconds"] >= 0
    assert lines == report.checks


def test_verify_fails_when_claude_ignores_the_trap(fake_claude: tuple[str, ...], tmp_path: os.PathLike[str]) -> None:
    silent = (*fake_claude[:-1], os.devnull)  # runs nothing: no model request ever reaches the trap
    with pytest.raises(VerifyFailed, match="ignores ANTHROPIC_BASE_URL"):
        verify(claude=silent, say=lambda _: None)


def test_main_rejects_half_a_probe() -> None:
    with pytest.raises(SystemExit):
        main(["--verify", "server-only"])
