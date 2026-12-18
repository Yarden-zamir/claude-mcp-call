import json
import os
import shutil
import signal
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from claude_mcp_call import Answer, Call, Client, DaemonError, ModelWasCalled, PoolSettings, ToolFailed, stop_daemon
from claude_mcp_call.config import Profile
from claude_mcp_call.daemon import Coalescer, NegativeCache, Options, _pid_alive, daemon_env
from claude_mcp_call.engine import ServerInfo


@pytest.fixture
def home(isolated_home: Path) -> Path:
    """The isolated HOME (see conftest) with one default profile."""
    (isolated_home / ".claude").mkdir()
    return isolated_home


@pytest.fixture
def sock(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A short cache folder (Unix socket paths are limited to ~104 bytes) whose daemon is stopped afterwards."""
    root = Path(tempfile.mkdtemp(prefix="cmcp"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    path = root / "claude-mcp-call" / "daemon.sock"
    yield path
    stop_daemon(path, timeout=10)
    pid_text = path.with_suffix(".pid").read_text().strip() if path.with_suffix(".pid").exists() else ""
    if pid_text.isdigit() and _pid_alive(int(pid_text)):
        os.kill(int(pid_text), signal.SIGKILL)
    shutil.rmtree(root, ignore_errors=True)


def client(fake: tuple[str, ...], **kwargs: object) -> Client:
    return Client(claude=fake, timeout=20, connect_timeout=10, **kwargs)  # ty: ignore[invalid-argument-type]


def pool_workers(status: dict[str, object]) -> list[dict[str, object]]:
    pools = status["pools"]
    assert isinstance(pools, list)
    return [w for p in pools for w in p["workers"]]


def wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.05)


# --- pure units ---------------------------------------------------------------------------------------


def test_coalescer_leads_joins_caches_and_expires() -> None:
    c = Coalescer()
    lead = c.claim("k", 1.0)
    assert lead.lead and lead.future is not None
    join = c.claim("k", 1.0)
    assert not join.lead and join.future is lead.future
    c.settle("k", lead.future, Answer("v"))
    assert join.future.result() == "v"
    hit = c.claim("k", 1.0)
    assert hit.answer == "v" and hit.future is None
    time.sleep(0.15)
    assert c.claim("k", 0.1).lead  # older than this caller's ttl: a new upstream call
    failed = c.claim("f", 5.0)
    assert failed.future is not None
    c.settle("f", failed.future, ToolFailed(Call("s", "t", {}), "boom"))
    assert c.claim("f", 5.0).lead  # failures are shared with joiners but never cached
    assert c.stats()["leads"] == 4 and c.stats()["joins"] == 1 and c.stats()["hits"] == 1


def test_coalescer_shares_errors_with_joiners() -> None:
    c = Coalescer()
    lead = c.claim("k", 1.0)
    join = c.claim("k", 1.0)
    assert lead.future is not None and join.future is not None
    c.settle("k", lead.future, error=ModelWasCalled("x"))
    with pytest.raises(ModelWasCalled):
        join.future.result()
    assert c.claim("k", 1.0).lead


def test_negative_cache_ttl_keeps_diagnostic(tmp_path: Path) -> None:
    neg = NegativeCache(0.2)
    profile = Profile("p", tmp_path, "config")
    neg.note(profile, None, [ServerInfo("dead", "needs-auth"), ServerInfo("ok", "connected"), ServerInfo("bad", "failed")])
    assert neg.denied(profile, None) == ("bad", "dead")
    assert neg.denied(profile, "/elsewhere") == ()
    time.sleep(0.25)
    assert neg.denied(profile, None) == ()  # new workers try them again
    assert set(neg.known(profile, None)) == {"bad", "dead"}  # the last diagnostic stays
    neg.note(profile, None, [ServerInfo("dead", "connected")])
    assert set(neg.known(profile, None)) == {"bad"}
    neg.clear()
    assert neg.known(profile, None) == {}


def test_options_normalize_paths_and_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "proj").mkdir()
    options = Options.make(profile="./prof", cwd="proj", builtin_tools=["WebFetch", "WebFetch"], deny=["b", "a"],
                           mcp_config=["cfg.json", '{"mcpServers": {}}'], claude=["claude"])
    assert options.profile == str((tmp_path / "prof").resolve())
    assert options.mode.cwd == str((tmp_path / "proj").resolve())
    assert options.mode.builtin_tools == ("WebFetch",) and options.mode.deny == ("a", "b")
    assert options.mode.mcp_config == (str((tmp_path / "cfg.json").resolve()), '{"mcpServers": {}}')
    assert Options.make(profile="work").profile == "work"
    assert Options.from_json(json.loads(json.dumps(options.to_json()))) == options


def test_daemon_env_scrubs_nested_session() -> None:
    env = daemon_env({"PATH": "/bin", "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/x", "CLAUDE_CODE_ENTRYPOINT": "cli",
                      "CLAUDE_CODE_SSE_PORT": "1", "ANTHROPIC_BASE_URL": "http://x", "ANTHROPIC_API_KEY": "k", "HOME": "/h"})
    assert env == {"PATH": "/bin", "ANTHROPIC_API_KEY": "k", "HOME": "/h"}


def test_socket_path_too_long_is_explained(fake_claude: tuple[str, ...], tmp_path: Path) -> None:
    deep = tmp_path / ("x" * 120) / "daemon.sock"
    with Client(claude=fake_claude, socket_path=deep) as c, pytest.raises(DaemonError, match="shorter XDG_CACHE_HOME"):
        c.status()


# --- the daemon -----------------------------------------------------------------------------------------


def test_auto_start_private_files_and_calls(fake_claude: tuple[str, ...], sock: Path) -> None:
    assert not sock.exists()
    with client(fake_claude) as c:
        assert c["echo"].echo(text="hi") == '{"text": "hi"}'
        status = c.status()
    folder = sock.parent
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_ISSOCK(sock.lstat().st_mode) and stat.S_IMODE(sock.lstat().st_mode) == 0o600
    for name in ("daemon.pid", "daemon.log"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert status["pid"] == int((folder / "daemon.pid").read_text()) != os.getpid()
    assert status["workers"] == 1 and status["socket"] == str(sock)
    assert stop_daemon(sock) is True
    assert not sock.exists() and stop_daemon(sock) is False


def test_slow_worker_never_blocks_fast_client(fake_claude: tuple[str, ...], sock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CMCP_BURST_AFTER", "0.3")
    slow, fast = client(fake_claude), client(fake_claude)
    try:
        slow["echo"].echo()  # warm: one worker
        assert len(pool_workers(slow.status())) == 1
        outcome: dict[str, object] = {}

        def run_slow() -> None:
            started = time.monotonic()
            outcome["answer"] = slow["echo"].sleep(seconds=4)
            outcome["seconds"] = time.monotonic() - started

        thread = threading.Thread(target=run_slow)
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(fast.status())))
        started = time.monotonic()
        assert fast["echo"].echo(text="fast") == '{"text": "fast"}'
        fast_seconds = time.monotonic() - started
        assert thread.is_alive(), "the fast call waited for the slow one"
        workers = pool_workers(fast.status())
        assert len(workers) == 2 and sum(bool(w["burst"]) for w in workers) == 1
        thread.join()
        assert outcome["answer"] == '{"seconds": 4}' and float(outcome["seconds"]) >= 4  # ty: ignore[invalid-argument-type]
        assert fast_seconds < 3.0, fast_seconds
        print(f"fast call through a burst worker: {fast_seconds:.2f} s while the slow call ran {outcome['seconds']:.2f} s")
    finally:
        slow.close()
        fast.close()


def test_call_each_runs_in_one_turn_on_one_worker(fake_claude: tuple[str, ...], sock: Path) -> None:
    with client(fake_claude) as c:
        c["echo"].echo()
        before = pool_workers(c.status())
        answers = c.call_each([c["echo"].call("echo", n=1), c["echo"].call("echo", n=2), c["echo"].call("fail")])
        after = pool_workers(c.status())
    assert answers[:2] == ['{"n": 1}', '{"n": 2}'] and isinstance(answers[2], ToolFailed)
    assert len(before) == len(after) == 1 and after[0]["turns"] == before[0]["turns"] + 1  # ty: ignore[unsupported-operator]


def test_five_identical_reads_make_one_upstream_call(fake_claude: tuple[str, ...], sock: Path, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    clients = [client(fake_claude) for _ in range(5)]
    try:
        clients[0]["echo"].echo()  # discovery and a warm worker
        barrier = threading.Barrier(5)
        answers: list[object] = [None] * 5

        def read(i: int) -> None:
            barrier.wait()
            answers[i] = clients[i]["echo"].run("sleep", seconds=1, coalesce_ttl=5)

        threads = [threading.Thread(target=read, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        def upstream() -> int:
            return sum(line.endswith(" mcp__echo__sleep") for line in log.read_text().splitlines())

        assert answers == ['{"seconds": 1}'] * 5
        assert upstream() == 1
        status = clients[0].status()
        coalesce = status["coalesce"]
        assert isinstance(coalesce, dict)
        assert coalesce["leads"] == 1 and coalesce["joins"] + coalesce["hits"] == 4
        assert len(pool_workers(status)) == 1  # joiners never took a worker
        assert clients[1]["echo"].run("sleep", seconds=1, coalesce_ttl=5) == '{"seconds": 1}'  # fresh: served from cache
        assert upstream() == 1
        clients[2]["echo"].run("sleep", seconds=1)  # no coalescing asked: a real call
        assert upstream() == 2
    finally:
        for c in clients:
            c.close()


def test_stale_socket_and_pidfile_are_replaced(fake_claude: tuple[str, ...], sock: Path) -> None:
    sock.parent.mkdir(parents=True, mode=0o700)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(sock))
    stale.close()  # the file stays, nobody listens: connect() is refused
    sock.with_suffix(".pid").write_text("999999\n")
    with pytest.raises(ConnectionRefusedError):
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(sock))
        finally:
            probe.close()
    with client(fake_claude) as c:
        assert c["echo"].echo(x=1) == '{"x": 1}'
        pid = c.status()["pid"]
    assert pid != 999999 and pid == int(sock.with_suffix(".pid").read_text())


def test_daemon_crash_recovery(fake_claude: tuple[str, ...], sock: Path) -> None:
    with client(fake_claude) as c:
        assert c["echo"].echo(n=1) == '{"n": 1}'
        first = c.status()["pid"]
        assert isinstance(first, int)
        errors: list[BaseException] = []

        def in_flight() -> None:
            try:
                c["echo"].sleep(seconds=5)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=in_flight)
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(c.status())))
        os.kill(first, signal.SIGKILL)
        thread.join(timeout=10)
        assert len(errors) == 1 and isinstance(errors[0], DaemonError) and "may or may not have run" in str(errors[0])
        wait_until(lambda: not _pid_alive(first))
        assert sock.exists()  # the crashed daemon left its socket behind
        assert c["echo"].echo(n=2) == '{"n": 2}'  # the same client reconnects to a fresh daemon
        second = c.status()["pid"]
    assert second != first


def test_idle_exit_waits_for_connections_and_workers(fake_claude: tuple[str, ...], sock: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CMCP_DAEMON_IDLE_EXIT", "0.5")
    monkeypatch.setenv("CMCP_WORKER_IDLE", "0.3")
    monkeypatch.setenv("CMCP_BURST_IDLE", "0.3")
    c = client(fake_claude)
    c["echo"].echo()
    pid = c.status()["pid"]
    assert isinstance(pid, int)
    wait_until(lambda: c.status()["workers"] == 0)  # the last worker exits after its idle time
    time.sleep(1.0)
    assert c.status()["pid"] == pid  # an open connection keeps the daemon
    c.close()
    wait_until(lambda: not sock.exists() and not _pid_alive(pid))


def test_model_was_called_reaches_the_client(fake_claude: tuple[str, ...], sock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_COST", "0.5")
    monkeypatch.setenv("FAKE_BAD_FROM", "2")
    with client(fake_claude) as c:
        with pytest.raises(ModelWasCalled, match="total_cost_usd"):
            c["echo"].echo()
        assert c.status()["workers"] == 0  # the broken worker is gone


# --- the hub: negative cache, precedence and profiles (in process) -------------------------------------


def test_negative_cache_denies_dead_servers_on_spawn_and_refresh_clears(fake_claude: tuple[str, ...], home: Path) -> None:
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10,
                settings=PoolSettings(burst_after=0.2, negative_ttl=60)) as c:
        c["echo"].echo()
        status = c.status()
        assert [row["server"] for row in status["negative_cache"]] == ["locked"]  # ty: ignore[not-iterable]
        with pytest.raises(ToolFailed, match="claude mcp login locked"):
            c["locked"].anything()
        assert pool_workers(status)[0]["deny"] == []  # the first boot knew nothing
        done = threading.Event()
        thread = threading.Thread(target=lambda: (c["echo"].sleep(seconds=2), done.set()))
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(c.status())))
        assert c["echo"].echo(b=1) == '{"b": 1}'  # served by a burst worker
        workers = pool_workers(c.status())
        assert not done.is_set() and len(workers) == 2
        assert sorted(w["deny"] for w in workers) == [[], ["locked"]]  # ty: ignore[invalid-argument-type]
        thread.join()
        # The burst worker never saw `locked`, yet the diagnostic stays.
        with pytest.raises(ToolFailed, match="claude mcp login locked"):
            c["locked"].anything()
        c.refresh()
        status = c.status()
        assert status["negative_cache"] == [] and status["pools"] == []
        c["echo"].echo()
        assert [row["server"] for row in c.status()["negative_cache"]] == ["locked"]  # ty: ignore[not-iterable]


def test_duplicate_connector_is_denied_once_so_the_plugin_shows(fake_claude: tuple[str, ...], home: Path) -> None:
    (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"echo@market": True}}))
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as c:
        names = {e.name for e in c.servers()}
        assert "claude.ai Echo" not in names and "echo" in names
        pool = c.status()["pools"][0]  # ty: ignore[not-subscriptable]
        assert pool["base_deny"] == ["claude.ai Echo"] and pool["spawned"] == 2
        assert pool_workers(c.status())[0]["deny"] == ["claude.ai Echo", "locked"]  # the restart also skips the dead one
        assert "locked" in names  # ...and keeps its diagnostic
        assert c["echo"].echo(k=1) == '{"k": 1}'


def test_multi_profile_routing(fake_claude: tuple[str, ...], home: Path) -> None:
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    (work / "fake.json").write_text(json.dumps({"extra": ["onlywork"]}))
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as c:
        assert c["echo"].whoami() == "default"  # connected in both: the default profile answers
        assert len(c.status()["pools"]) == 1  # ty: ignore[invalid-argument-type]  # the other profile is not started for it
        assert c["onlywork"].hi(x=1) == '{"x": 1}'  # only in work: routed there
        assert {(e.profile.name, e.name) for e in c.servers()} >= {("default", "echo"), ("work", "echo"), ("work", "onlywork")}
    with Client(daemon=False, claude=fake_claude, profile="work", timeout=20, connect_timeout=10) as c:
        assert c["echo"].whoami() == str(work.resolve())
    with Client(daemon=False, claude=fake_claude, profile=str(work), timeout=20, connect_timeout=10) as c:
        assert c["onlywork"].hi() == "{}"
    with Client(daemon=False, claude=fake_claude, profile="nope", timeout=20, connect_timeout=10) as c, \
            pytest.raises(ToolFailed, match="unknown profile 'nope'"):
        c["echo"].echo()


def test_unroutable_calls_fail_in_place(fake_claude: tuple[str, ...], home: Path) -> None:
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as c:
        out = c.call_each([Call("ghost", "x", {}), Call("echo", "echo", {"a": 1})])
        assert isinstance(out[0], ToolFailed) and "unknown server 'ghost'" in out[0].reason
        assert out[1] == '{"a": 1}'


def test_joiners_get_the_leaders_error(fake_claude: tuple[str, ...], home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_COST", "0.5")
    monkeypatch.setenv("FAKE_BAD_FROM", "2")  # boot is fine; the first call costs money
    with Client(daemon=False, claude=fake_claude, timeout=20, connect_timeout=10) as c:
        c.servers()  # discovery first, so the three reads start together
        results: list[object] = []
        barrier = threading.Barrier(3)

        def read() -> None:
            barrier.wait()
            try:
                results.append(c["echo"].run("sleep", seconds=0.5, coalesce_ttl=5))
            except BaseException as exc:
                results.append(exc)

        threads = [threading.Thread(target=read) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads), "a joiner hung after its leader failed"
        assert len(results) == 3 and all(isinstance(r, ModelWasCalled) for r in results)
        assert c.status()["coalesce"]["joins"] >= 1  # ty: ignore[not-subscriptable]
