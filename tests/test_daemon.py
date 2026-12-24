import contextlib
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import ClassVar

import pytest

from claude_mcp_call import (
    Answer,
    Call,
    Client,
    DaemonError,
    ModelWasCalled,
    PoolSettings,
    ToolFailed,
    WorkerError,
    daemon,
    stop_daemon,
)
from claude_mcp_call.config import Profile
from claude_mcp_call.daemon import (
    PROTOCOL,
    Coalescer,
    Hub,
    Mode,
    NegativeCache,
    Options,
    Pool,
    Slot,
    _locked,
    _pid_alive,
    daemon_env,
    is_older,
    socket_dir,
)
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


def test_negative_cache_is_per_pool_and_keeps_diagnostic(tmp_path: Path) -> None:
    neg = NegativeCache(0.2)
    pool = (str(tmp_path), Mode())
    other = (str(tmp_path), Mode(claude=("other-claude",)))
    neg.note(pool, [ServerInfo("dead", "needs-auth"), ServerInfo("ok", "connected"), ServerInfo("bad", "failed")], time.monotonic())
    assert neg.denied(pool) == ("bad", "dead")
    assert neg.denied(other) == () and neg.known(other) == {}  # another configuration is unaffected
    assert not neg.expired(pool, "dead")
    time.sleep(0.25)
    assert neg.denied(pool) == ()  # new workers try them again
    assert neg.expired(pool, "dead") and not neg.expired(pool, "ok")
    assert set(neg.known(pool)) == {"bad", "dead"}  # the last diagnostic stays
    neg.note(pool, [ServerInfo("dead", "connected")], time.monotonic())
    assert set(neg.known(pool)) == {"bad"}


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
                      "CLAUDE_CODE_SSE_PORT": "1", "ANTHROPIC_BASE_URL": "http://x", "ANTHROPIC_API_KEY": "k", "HOME": "/h",
                      "CMCP_MCP_TOKEN": "proxy-bearer"})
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


def test_chrome_pool_stays_single_worker(fake_claude: tuple[str, ...], sock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CMCP_BURST_AFTER", "0.2")
    first, second = client(fake_claude, chrome=True), client(fake_claude, chrome=True)
    try:
        first["echo"].echo()  # warm: one chrome worker
        assert len(pool_workers(first.status())) == 1
        outcome: dict[str, object] = {}

        def run_slow() -> None:
            outcome["answer"] = first["echo"].sleep(seconds=1.5)

        thread = threading.Thread(target=run_slow)
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(second.status())))
        assert second["echo"].echo(text="after") == '{"text": "after"}'
        thread.join()
        assert outcome["answer"] == '{"seconds": 1.5}'
        status = second.status()
        pools = status["pools"]
        assert isinstance(pools, list) and len(pools) == 1
        assert pools[0]["spawned"] == 1 and len(pools[0]["workers"]) == 1
    finally:
        first.close()
        second.close()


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
        with pytest.raises(ModelWasCalled):
            c["echo"].echo()  # the pool refuses work until refresh; no worker starts
        assert c.status()["pools"][0]["spawned"] == 1  # ty: ignore[not-subscriptable]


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


# --- review round 1 -------------------------------------------------------------------------------------


def opts(fake: tuple[str, ...], **kwargs: object) -> Options:
    return Options.make(claude=fake, timeout=20, connect_timeout=10, **kwargs)  # ty: ignore[invalid-argument-type]


def test_profiles_are_keyed_by_folder_and_pins_stay_private(fake_claude: tuple[str, ...], home: Path, tmp_path: Path) -> None:
    a, b = tmp_path / "a" / ".claude", tmp_path / "b" / ".claude"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    (b / "fake.json").write_text(json.dumps({"extra": ["external"]}))
    hub = Hub()
    try:
        assert hub.call_each([Call("echo", "whoami", {})], opts(fake_claude, profile=str(a))) == [str(a.resolve())]
        assert hub.call_each([Call("echo", "whoami", {})], opts(fake_claude, profile=str(b))) == [str(b.resolve())]
        assert hub.call_each([Call("external", "hi", {})], opts(fake_claude, profile=str(b))) == ["{}"]
        # A client without a profile never routes to a folder another client pinned.
        out = hub.call_each([Call("external", "hi", {})], opts(fake_claude))
        assert isinstance(out[0], ToolFailed) and "unknown server 'external'" in out[0].reason
        assert "external" not in {e.name for e in hub.servers(opts(fake_claude))}
        assert hub.call_each([Call("echo", "whoami", {})], opts(fake_claude)) == ["default"]
    finally:
        hub.close()


def test_model_call_on_a_secondary_profile_fails_discovery(fake_claude: tuple[str, ...], home: Path) -> None:
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    (work / "fake.json").write_text(json.dumps({"cost": "0.5", "bad_from": 1}))
    hub = Hub()
    try:
        assert hub.call_each([Call("echo", "echo", {"d": 1})], opts(fake_claude)) == ['{"d": 1}']  # default only
        with pytest.raises(ModelWasCalled):
            hub.servers(opts(fake_claude))  # never a partial list
        with pytest.raises(ModelWasCalled):
            hub.call_each([Call("ghost", "x", {})], opts(fake_claude))  # routing that starts `work` fails the same way
    finally:
        hub.close()


def test_burst_boot_model_call_poisons_the_pool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    boots: list[int] = []

    class StubWorker:
        def __init__(self, **_: object) -> None:
            self.boot_seconds = 0.0

        def start(self) -> StubWorker:
            boots.append(1)
            if len(boots) >= 2:
                raise ModelWasCalled("the burst worker reported a cost")
            return self

        def alive(self) -> bool:
            return True

        def close(self) -> None:
            pass

    monkeypatch.setattr(daemon, "Worker", StubWorker)
    pool = Pool(Profile("p", tmp_path, "config"), Mode(), Options(), settings=PoolSettings(burst_after=0.1), base_deny=(),
                negative=NegativeCache(60), generation=0, log=lambda _: None)
    first = pool.acquire()
    with pytest.raises(ModelWasCalled, match="burst"):
        pool.acquire()  # the burst boot failed: the waiter gets it although a live worker exists
    pool.release(first)
    with pytest.raises(ModelWasCalled, match="burst"):
        pool.acquire()  # the live worker is not handed out again
    time.sleep(0.3)
    assert len(boots) == 2 and pool.count() == 0  # never retried


def test_concurrent_reads_never_see_a_partial_registry(fake_claude: tuple[str, ...], home: Path) -> None:
    (home / ".claude" / "fake.json").write_text(json.dumps({"extra": [f"srv{i:03d}" for i in range(120)]}))
    hub = Hub()
    options = opts(fake_claude)
    try:
        expected = len(hub.servers(options))
        assert expected >= 125
        errors: list[BaseException] = []
        counts: list[int] = []
        stop = time.monotonic() + 2.0

        def read() -> None:
            while time.monotonic() < stop:
                try:
                    counts.append(len(hub.servers(options)))
                    assert hub.schema("srv007", "hi", options).name == "hi"
                except BaseException as exc:
                    errors.append(exc)

        def write() -> None:
            while time.monotonic() < stop:
                try:
                    hub.call_each([Call("srv001", "hi", {})], options)
                except BaseException as exc:
                    errors.append(exc)

        threads = [threading.Thread(target=read) for _ in range(4)] + [threading.Thread(target=write) for _ in range(3)]
        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)  # switch threads as often as possible, so an unlocked table would be caught mid-update
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            sys.setswitchinterval(interval)
        assert errors == [] and counts and set(counts) == {expected}
    finally:
        hub.close()


def test_refresh_isolates_old_calls_caches_and_writes(fake_claude: tuple[str, ...], home: Path, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    hub = Hub()
    options = opts(fake_claude)
    read = [Call("echo", "sleep", {"seconds": 1.5})]

    def upstream() -> int:
        return sum(line.endswith(" mcp__echo__sleep") for line in log.read_text().splitlines()) if log.exists() else 0

    try:
        hub.call_each([Call("echo", "echo", {})], options)
        old_pool = hub._pools[(str((home / ".claude").resolve()), options.mode)]
        results: dict[str, object] = {}
        first = threading.Thread(target=lambda: results.update(a=hub.call_each(read, options, 30)))
        first.start()
        wait_until(lambda: upstream() == 1)
        hub.refresh()
        # An identical read after the refresh must not join the old in-flight call...
        second = threading.Thread(target=lambda: results.update(b=hub.call_each(read, options, 30)))
        second.start()
        first.join()
        second.join()
        assert results["a"] == results["b"] == ['{"seconds": 1.5}']
        assert upstream() == 2
        coalesce = hub.status()["coalesce"]
        assert coalesce["leads"] == 1 and coalesce["joins"] == 0  # ty: ignore[not-subscriptable]
        # ...and the next one is served by the new generation's answer.
        assert hub.call_each(read, options, 30) == ['{"seconds": 1.5}'] and upstream() == 2
        # A retired pool's late write never lands in the new generation.
        snapshots = dict(hub._snapshots)
        hub._record(old_pool, Slot((), False), [ServerInfo("stale", "connected")])
        assert hub._snapshots == snapshots
    finally:
        hub.close()


def test_expired_failure_is_rechecked_on_a_new_worker(fake_claude: tuple[str, ...], home: Path, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    ok = tmp_path / "locked-ok"
    monkeypatch.setenv("FAKE_LOCKED_OK_FILE", str(ok))
    hub = Hub(settings=PoolSettings(negative_ttl=1.0, burst_idle=0.2, last_idle=0.2))
    options = opts(fake_claude)
    try:
        out = hub.call_each([Call("locked", "hi", {})], options)
        assert isinstance(out[0], ToolFailed) and "claude mcp login locked" in out[0].reason
        ok.touch()  # the user logs in
        out = hub.call_each([Call("locked", "hi", {})], options)
        assert isinstance(out[0], ToolFailed)  # inside the deny period: fails fast, no new worker
        assert hub.status()["pools"][0]["spawned"] == 1  # ty: ignore[not-subscriptable]
        wait_until(lambda: hub.worker_count() == 0)  # every worker reaped
        time.sleep(1.0)
        assert hub.call_each([Call("locked", "hi", {})], options) == ["{}"]
        assert hub.status()["negative_cache"] == []
    finally:
        hub.close()


def test_negative_cache_is_scoped_to_the_server_configuration(fake_claude: tuple[str, ...], home: Path) -> None:
    hub = Hub()
    try:
        assert isinstance(hub.call_each([Call("locked", "hi", {})], opts(fake_claude))[0], ToolFailed)
        healthy = opts((*fake_claude, "--fake-locked-ok"))
        assert hub.call_each([Call("locked", "hi", {})], healthy) == ["{}"]
        pools = {tuple(p["workers"][0]["deny"]) for p in hub.status()["pools"]}  # ty: ignore[not-iterable]
        assert pools == {()}  # the healthy configuration never denied it
    finally:
        hub.close()


def test_specs_follow_an_offer_change(fake_claude: tuple[str, ...], home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_COLLIDE_FROM", "3")  # from turn 3, echo owns extra__hi and echo__extra drops hi
    hub = Hub()
    options = opts(fake_claude)
    try:
        assert "hi" in {s.name for s in hub.tools("echo-extra", options)}
        for _ in range(3):
            hub.call_each([Call("echo", "echo", {})], options)
        assert hub.call_each([Call("echo", "extra__hi", {})], options) == ["echo:extra__hi"]
        assert "extra__hi" in {s.name for s in hub.tools("echo", options)}
        assert "hi" not in {s.name for s in hub.tools("echo-extra", options)}
        entry = next(e for e in hub.servers(options) if e.name == "echo")
        assert "extra__hi" in {s.name for s in entry.tools}
    finally:
        hub.close()


def test_custom_socket_folder_is_checked_not_changed_and_relative_paths_work(
        fake_claude: tuple[str, ...], home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(tempfile.mkdtemp(prefix="cmcp"))
    shared, relative = root / "pub" / "d.sock", root / "private" / "daemon.sock"
    try:
        shared.parent.mkdir()
        shared.parent.chmod(0o755)
        with Client(claude=fake_claude, socket_path=shared, autostart=False) as c, \
                pytest.raises(DaemonError, match="no claude-mcp-call daemon"):
            c.status()
        assert stat.S_IMODE(shared.parent.stat().st_mode) == 0o755
        with client(fake_claude, socket_path=shared) as c:
            assert c["echo"].echo(s=1) == '{"s": 1}'
        assert stat.S_IMODE(shared.parent.stat().st_mode) == 0o755 and stat.S_IMODE(shared.lstat().st_mode) == 0o600
        assert stop_daemon(shared)
        loose = root / "loose"
        loose.mkdir()
        loose.chmod(0o777)
        with Client(claude=fake_claude, socket_path=loose / "d.sock") as c, pytest.raises(DaemonError, match="writable only by you"):
            c.status()
        assert stat.S_IMODE(loose.stat().st_mode) == 0o777
        monkeypatch.chdir(root)
        with client(fake_claude, socket_path="private/daemon.sock") as c:
            assert c["echo"].echo(r=1) == '{"r": 1}'
        assert stat.S_ISSOCK(relative.lstat().st_mode) and not (root / "private" / "private").exists()
        assert stat.S_IMODE(relative.parent.stat().st_mode) == 0o700
        assert stop_daemon(Path("private/daemon.sock"))
    finally:
        for path in (shared, relative):
            stop_daemon(path, timeout=5)
        shutil.rmtree(root, ignore_errors=True)


def test_unserializable_input_leaves_nothing_pending(fake_claude: tuple[str, ...], sock: Path) -> None:
    with client(fake_claude) as c:
        c["echo"].echo()
        for _ in range(3):
            with pytest.raises(TypeError):
                c["echo"].echo(bad=object())
        assert c._conn is not None and c._conn._pending == {}
        assert c["echo"].echo(n=1) == '{"n": 1}'


# --- review round 2 -------------------------------------------------------------------------------------


def write_config(data: dict[str, object]) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "claude-mcp-call" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_negative_deadline_is_not_extended_by_routine_reports() -> None:
    neg = NegativeCache(0.3)
    pool = ("/p", Mode())
    started = time.monotonic()
    neg.note(pool, [ServerInfo("dead", "needs-auth")], started)
    for _ in range(4):
        time.sleep(0.1)
        neg.note(pool, [ServerInfo("dead", "needs-auth")], started)  # the same old worker reports it again
    assert neg.expired(pool, "dead")
    neg.note(pool, [ServerInfo("dead", "needs-auth")], time.monotonic())  # a worker started after the period: a recheck
    assert not neg.expired(pool, "dead") and neg.denied(pool) == ("dead",)


def test_configured_external_default_is_routed_and_listed(fake_claude: tuple[str, ...], home: Path, tmp_path: Path) -> None:
    external = tmp_path / "ext" / ".claude"
    external.mkdir(parents=True)
    (external / "fake.json").write_text(json.dumps({"extra": ["extonly"]}))
    write_config({"default_profile": str(external)})
    hub = Hub()
    try:
        assert hub.call_each([Call("echo", "whoami", {})], opts(fake_claude)) == [str(external.resolve())]
        assert hub.call_each([Call("extonly", "hi", {})], opts(fake_claude)) == ["{}"]
        listed = {(e.profile.path, e.name) for e in hub.servers(opts(fake_claude))}
        assert (external.resolve(), "extonly") in listed and (external.resolve(), "echo") in listed
    finally:
        hub.close()


def test_invalid_configured_default_never_falls_back(fake_claude: tuple[str, ...], home: Path) -> None:
    write_config({"default_profile": "nope"})
    hub = Hub()
    try:
        out = hub.call_each([Call("echo", "whoami", {})], opts(fake_claude))
        assert isinstance(out[0], ToolFailed) and "unknown profile 'nope'" in out[0].reason
        with pytest.raises(daemon.ConfigError, match="unknown profile 'nope'"):
            hub.servers(opts(fake_claude))
        assert hub.worker_count() == 0
    finally:
        hub.close()


def test_poisoned_pool_serves_no_cache_join_or_snapshot(fake_claude: tuple[str, ...], home: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_COST", "0.5")
    monkeypatch.setenv("FAKE_BAD_FROM", "3")  # boot (1) and the cached read (2) are fine, turn 3 costs money
    hub = Hub()
    options = opts(fake_claude)
    try:
        assert hub.call_each([Call("echo", "echo", {"q": 1})], options, 60) == ['{"q": 1}']
        with pytest.raises(ModelWasCalled):
            hub.call_each([Call("echo", "echo", {"q": 2})], options)
        depths = []
        for _ in range(10):
            with pytest.raises(ModelWasCalled) as caught:
                hub.call_each([Call("echo", "echo", {"q": 1})], options, 60)  # the cached answer is not served
            depths.append(len(traceback.extract_tb(caught.value.__traceback__)))
        assert len(set(depths)) == 1  # a fresh exception each time: no growing traceback
        with pytest.raises(ModelWasCalled):
            hub.servers(options)
        with pytest.raises(ModelWasCalled):
            hub.schema("echo", "echo", options)
        status = hub.status()
        assert status["coalesce"]["hits"] == 0 and status["pools"][0]["poisoned"]  # ty: ignore[not-subscriptable]
        assert hub.refresh()["generation"] == 1  # status and refresh still work
    finally:
        hub.close()


def consistent(entries: list) -> list[str]:
    """Servers whose published specs disagree with their own published tool list."""
    return [e.name for e in entries if e.info.tools_known and {s.name for s in e.tools} != set(e.info.tool_names)]


def test_each_publication_is_one_workers_complete_view(fake_claude: tuple[str, ...], home: Path, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    collide = tmp_path / "collide"
    monkeypatch.setenv("FAKE_COLLIDE_FILE", str(collide))  # workers started after this file exists see `hi` moved to echo
    hub = Hub(settings=PoolSettings(burst_after=0.2))
    options = opts(fake_claude)
    try:
        hub.call_each([Call("echo", "echo", {})], options)  # the warm worker: old view
        collide.touch()
        thread = threading.Thread(target=hub.call_each, args=([Call("echo", "sleep", {"seconds": 1.0})], options))
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(hub.status())))
        hub.call_each([Call("echo", "echo", {})], options)  # a burst worker: new view, published with its own specs
        assert consistent(hub.servers(options)) == []
        assert "extra__hi" in {s.name for s in hub.tools("echo", options)}
        thread.join()  # the warm worker publishes its unchanged old view: with its own old specs, never the burst's
        assert consistent(hub.servers(options)) == []
        assert "hi" in {s.name for s in hub.tools("echo-extra", options)}
        assert len(pool_workers(hub.status())) == 2
    finally:
        hub.close()


def test_recovery_outdates_older_workers(fake_claude: tuple[str, ...], home: Path, tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    ok = tmp_path / "locked-ok"
    monkeypatch.setenv("FAKE_LOCKED_OK_FILE", str(ok))
    hub = Hub(settings=PoolSettings(negative_ttl=0.5, burst_after=0.2))
    options = opts(fake_claude)
    try:
        assert isinstance(hub.call_each([Call("locked", "hi", {})], options)[0], ToolFailed)
        ok.touch()
        time.sleep(0.6)
        assert hub.call_each([Call("locked", "hi", {})], options) == ["{}"]  # rechecked on a new worker
        thread = threading.Thread(target=hub.call_each, args=([Call("echo", "sleep", {"seconds": 1.0})], options))
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(hub.status())))
        # The recovered worker is busy; the old one (which saw `locked` dead) must not answer.
        assert hub.call_each([Call("locked", "hi", {"again": 1})], options) == ['{"again": 1}']
        thread.join()
        assert hub.status()["negative_cache"] == []
    finally:
        hub.close()


def test_retire_older_closes_busy_slots_on_release(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    closed: list[int] = []

    class StubWorker:
        count = 0

        def __init__(self, **_: object) -> None:
            StubWorker.count += 1
            self.n = StubWorker.count
            self.boot_seconds = 0.0

        def start(self) -> StubWorker:
            return self

        def alive(self) -> bool:
            return True

        def close(self) -> None:
            closed.append(self.n)

    monkeypatch.setattr(daemon, "Worker", StubWorker)
    pool = Pool(Profile("p", tmp_path, "config"), Mode(), Options(), settings=PoolSettings(burst_after=0.05), base_deny=(),
                negative=NegativeCache(60), generation=0, log=lambda _: None)
    old = pool.acquire()
    time.sleep(0.01)
    assert pool.retire_older(time.monotonic()) == []  # busy: closes on release
    pool.release(old)
    assert closed == [1]
    fresh = pool.acquire()
    assert fresh is not old and fresh.worker.n == 2  # ty: ignore[missing-attribute]


def test_pending_server_gets_another_chance(fake_claude: tuple[str, ...], home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PENDING_TURNS", "3")
    hub = Hub()
    options = Options.make(claude=fake_claude, timeout=20, connect_timeout=0.01)
    try:
        answers = [hub.call_each([Call("slow", "hi", {"n": i})], options)[0] for i in range(4)]
        assert any(a == f'{{"n": {i}}}' for i, a in enumerate(answers)), answers
        assert hub.dispatched >= 1
        assert hub.call_each([Call("slow", "hi", {})], options) == ["{}"]
    finally:
        hub.close()


def test_concurrent_cold_starts_leave_one_daemon_and_stop_confirms(fake_claude: tuple[str, ...], sock: Path) -> None:
    clients = [client(fake_claude) for _ in range(10)]
    pids: list[object] = []
    barrier = threading.Barrier(10)

    def start(c: Client) -> None:
        barrier.wait()
        pids.append(c.status()["pid"])

    threads = [threading.Thread(target=start, args=(c,)) for c in clients]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for c in clients:
        c.close()
    assert len(set(pids)) == 1
    assert stop_daemon(sock) is True
    time.sleep(2.0)  # a late contender would have bound by now
    assert not sock.exists() and not _locked(sock.with_suffix(".pid"))
    assert stop_daemon(sock) is False


@pytest.mark.parametrize(("version", "than", "older"), [
    ("1.1.0", "1.2.0", True), ("1.9.0", "1.10.0", True), ("1.2.0", "1.2.0", False), ("1.3.0", "1.2.0", False),
    ("0", "1.2.0", False), ("1.1.0", "0", False), (None, "1.2.0", False),
])
def test_is_older(version: object, than: str, older: bool) -> None:
    assert is_older(version, than) is older


def test_a_newer_client_replaces_the_daemon_that_an_upgrade_left_behind(
        fake_claude: tuple[str, ...], sock: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("claude_mcp_call.daemon.VERSION", "1.2.0")
    sock.parent.mkdir(parents=True, mode=0o700)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(8)
    asked: list[str] = []

    def old_daemon() -> None:
        conn, _ = listener.accept()
        with conn, conn.makefile("rb") as lines:
            for line in lines:
                request = json.loads(line)
                asked.append(request["method"])
                result = {"protocol": PROTOCOL, "version": "1.1.0", "pid": 1}
                conn.sendall(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode() + b"\n")
                if request["method"] == "shutdown":
                    listener.close()
                    sock.unlink()
                    return

    thread = threading.Thread(target=old_daemon)
    thread.start()
    with client(fake_claude) as c:
        assert c.status()["pid"] != 1
    thread.join(timeout=10)
    assert asked == ["hello", "shutdown"]


def test_stop_daemon_reports_an_unconfirmed_shutdown(sock: Path) -> None:
    sock.parent.mkdir(parents=True, mode=0o700)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(8)
    stop = threading.Event()

    def serve() -> None:  # answers, but never goes away
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            with conn, contextlib.suppress(OSError):
                conn.recv(1024)
                conn.sendall(b'{"jsonrpc":"2.0","id":1,"result":{"stopping":true}}\n')

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        with pytest.raises(DaemonError, match="did not confirm"):
            stop_daemon(sock, timeout=0.5)
    finally:
        stop.set()
        thread.join()
        listener.close()
        sock.unlink()


def test_socket_folder_creation_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "new" / "d.sock"
    original = Path.mkdir

    def racing(self: Path, *args: object, **kwargs: object) -> None:
        original(self, mode=0o700, parents=True, exist_ok=True)  # another client got there first
        original(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(Path, "mkdir", racing)
    assert socket_dir(target, create=True) == target.parent
    loose = tmp_path / "loose" / "d.sock"

    def racing_loose(self: Path, *args: object, **kwargs: object) -> None:
        original(self, mode=0o700, parents=True, exist_ok=True)
        self.chmod(0o777)  # ...and made it writable by others
        original(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(Path, "mkdir", racing_loose)
    with pytest.raises(DaemonError, match="writable only by you"):
        socket_dir(loose, create=True)


def test_close_racing_routing_and_dispatch_leaves_no_worker(fake_claude: tuple[str, ...], home: Path) -> None:
    hub = Hub()
    options = opts(fake_claude)
    route = hub._route

    def route_then_close(call: Call, options: Options, exact: bool = False) -> tuple[Profile, Call]:
        result = route(call, options, exact)
        hub.close()  # the client closes between routing and pool selection
        return result

    hub._route = route_then_close
    with pytest.raises(DaemonError, match="closed"):
        hub.call_each([Call("echo", "echo", {})], options)
    time.sleep(0.3)
    assert hub.worker_count() == 0 and hub._pools == {}

    hub = Hub()
    errors: list[BaseException] = []

    def slow() -> None:
        try:
            hub.call_each([Call("echo", "sleep", {"seconds": 2})], options)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=slow)
    thread.start()
    wait_until(lambda: any(w["busy"] for w in pool_workers(hub.status())))
    hub.close()
    thread.join(timeout=20)
    assert not thread.is_alive() and hub.worker_count() == 0  # the call ended (finished or failed); no worker is left
    with pytest.raises(DaemonError, match="closed"):
        hub.call_each([Call("echo", "echo", {})], options)
    assert hub.worker_count() == 0


# --- review round 3 -------------------------------------------------------------------------------------


def test_negative_recovery_needs_a_worker_started_after_the_failure() -> None:
    neg = NegativeCache(60)
    pool = ("/p", Mode())
    old_worker = time.monotonic()
    time.sleep(0.01)
    neg.note(pool, [ServerInfo("x", "failed")], old_worker)
    assert neg.note(pool, [ServerInfo("x", "connected")], old_worker) == set()  # connected before the failure
    assert neg.denied(pool) == ("x",)
    assert neg.note(pool, [ServerInfo("x", "connected")], time.monotonic()) == {"x"}  # a newer worker: recovered
    assert neg.known(pool) == {}


def test_default_profile_slugs_do_not_depend_on_other_clients(fake_claude: tuple[str, ...], sock: Path, home: Path,
                                                             tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "exec.log"
    monkeypatch.setenv("FAKE_EXEC_LOG", str(log))
    (home / ".claude" / "fake.json").write_text(json.dumps({"extra": ["alpha"]}))
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text("{}")
    (work / "fake.json").write_text(json.dumps({"extra": ["plugin:alpha:alpha"]}))
    first, second = client(fake_claude), client(fake_claude)
    try:
        assert first["alpha"].hi(n=1) == '{"n": 1}'
        listed = {(e.profile.name, e.name): e.slug for e in second.servers()}  # starts the work profile too
        assert listed[("default", "alpha")] == "alpha" and listed[("work", "plugin:alpha:alpha")] == "alpha"
        assert first["alpha"].hi(n=2) == '{"n": 2}'
        wires = [line.split()[1] for line in log.read_text().splitlines()]
        assert wires == ["mcp__alpha__hi", "mcp__alpha__hi"]  # the same server both times
        assert second["plugin:alpha:alpha"].hi() == "{}"  # the other one stays reachable by its exact name
    finally:
        first.close()
        second.close()


def test_custom_socket_metadata_never_touches_sibling_files(fake_claude: tuple[str, ...], home: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(tempfile.mkdtemp(prefix="cmcp"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))
    folder = root / "jobs"
    folder.mkdir(mode=0o700)
    target = folder / "job.sock"
    pid, log = folder / "job.pid", folder / "job.log"
    pid.write_text("not ours\n")
    log.write_bytes(b"L" * 1_000_001)
    try:
        with client(fake_claude, socket_path=target) as c:
            assert c["echo"].echo(j=1) == '{"j": 1}'
        assert stop_daemon(target) is True
        assert pid.read_text() == "not ours\n" and log.read_bytes() == b"L" * 1_000_001
        assert sorted(p.name for p in folder.iterdir()) == ["job.log", "job.pid"]
        meta = daemon.meta_paths(target)
        assert meta.pidfile.parent.parent == root / "cache" / "claude-mcp-call" / "sockets" and meta.log.exists()
        assert stat.S_IMODE(meta.pidfile.parent.stat().st_mode) == 0o700
    finally:
        stop_daemon(target, timeout=5)
        shutil.rmtree(root, ignore_errors=True)


def test_recovery_seen_by_a_burst_worker_outdates_the_old_one(fake_claude: tuple[str, ...], home: Path, tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    ok = tmp_path / "locked-ok"
    monkeypatch.setenv("FAKE_LOCKED_OK_FILE", str(ok))
    hub = Hub(settings=PoolSettings(negative_ttl=0.5, burst_after=0.2))
    options = opts(fake_claude)
    try:
        assert isinstance(hub.call_each([Call("locked", "hi", {})], options)[0], ToolFailed)
        ok.touch()
        time.sleep(0.6)  # the deny period ends: new workers include `locked` again
        thread = threading.Thread(target=hub.call_each, args=([Call("echo", "sleep", {"seconds": 1.5})], options))
        thread.start()
        wait_until(lambda: any(w["busy"] for w in pool_workers(hub.status())))
        assert hub.call_each([Call("echo", "echo", {})], options) == ['{}']  # a burst worker sees `locked` connected
        assert hub.call_each([Call("locked", "hi", {})], options) == ["{}"]
        thread.join()  # the old worker ends its call: its stale needs-auth report must not come back
        assert hub.status()["negative_cache"] == []
        assert hub.call_each([Call("locked", "hi", {"n": 2})], options) == ['{"n": 2}']
        assert all(not w["retiring"] for w in pool_workers(hub.status()))
    finally:
        hub.close()


class _Stub:
    """A stand-in Worker for pool tests."""

    made: ClassVar[list[_Stub]] = []
    closed: ClassVar[list[int]] = []

    def __init__(self, **_: object) -> None:
        self.n = len(_Stub.made) + 1
        self.boot_seconds = 0.0
        _Stub.made.append(self)

    def start(self) -> _Stub:
        return self

    def alive(self) -> bool:
        return True

    def close(self) -> None:
        _Stub.closed.append(self.n)


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> type[_Stub]:
    _Stub.made, _Stub.closed = [], []
    monkeypatch.setattr(daemon, "Worker", _Stub)
    return _Stub


def stub_pool(tmp_path: Path, **settings: float) -> Pool:
    return Pool(Profile("p", tmp_path, "config"), Mode(), Options(), settings=PoolSettings(**settings), base_deny=(),  # ty: ignore[invalid-argument-type]
                negative=NegativeCache(60), generation=0, log=lambda _: None)


def test_busy_retiring_workers_count_toward_capacity(stub: type[_Stub], tmp_path: Path) -> None:
    pool = stub_pool(tmp_path, max_workers=2, burst_after=0.05)
    a = pool.acquire()
    b = pool.acquire()  # a burst worker
    assert len(stub.made) == 2
    assert pool.retire_older(time.monotonic()) == []  # both busy: they keep running until released
    got: list[Slot] = []
    thread = threading.Thread(target=lambda: got.append(pool.acquire()))
    thread.start()
    time.sleep(0.4)
    assert len(stub.made) == 2 and pool.count() == 2 and not got  # at capacity: no third process
    pool.release(a)  # the retired worker closes, which makes room
    thread.join(timeout=5)
    assert len(got) == 1 and len(stub.made) == 3 and stub.closed == [1] and pool.count() == 2
    pool.release(b)
    pool.close()


def test_close_drains_a_boot_in_progress(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    events: list[str] = []
    entered, go = threading.Event(), threading.Event()

    class Paused:
        def __init__(self, **_: object) -> None:
            entered.set()
            go.wait(5)
            events.append("constructed")
            self.boot_seconds = 0.0

        def start(self) -> Paused:
            events.append("start")
            return self

        def alive(self) -> bool:
            return True

        def close(self) -> None:
            events.append("worker closed")

    monkeypatch.setattr(daemon, "Worker", Paused)
    pool = stub_pool(tmp_path)
    def wait_for_worker() -> None:
        with contextlib.suppress(WorkerError):
            pool.acquire()  # fails once the pool closes

    waiter = threading.Thread(target=wait_for_worker, daemon=True)
    waiter.start()
    assert entered.wait(5)
    closer = threading.Thread(target=lambda: (pool.close(), events.append("pool closed")))
    closer.start()
    time.sleep(0.3)
    assert "pool closed" not in events  # close waits for the boot
    go.set()
    closer.join(timeout=5)
    assert events == ["constructed", "worker closed", "pool closed"]  # never started after close


def test_construction_and_thread_failures_roll_the_slot_back(stub: type[_Stub], tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    pool = stub_pool(tmp_path)
    fail = [True]
    real_init = _Stub.__init__

    def init(self: _Stub, **kwargs: object) -> None:
        if fail[0]:
            raise OSError("no such file: claude")
        real_init(self, **kwargs)

    monkeypatch.setattr(_Stub, "__init__", init)
    with pytest.raises(WorkerError, match="could not start Claude Code: no such file"):
        pool.acquire()
    assert pool.count() == 0
    fail[0] = False
    slot = pool.acquire()  # a later acquire retries
    assert slot.worker is not None
    pool.release(slot)
    pool.close()

    class NoThreads(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    pool = stub_pool(tmp_path)
    monkeypatch.setattr(daemon.threading, "Thread", NoThreads)
    with pytest.raises(WorkerError, match="could not start a boot thread"):
        pool.acquire()
    assert pool.count() == 0


def test_missing_claude_is_reported_not_unknown(isolated_home: Path, tmp_path: Path) -> None:
    for name in ("a", "b"):
        folder = isolated_home / f".claude-{name}"
        folder.mkdir()
        (folder / "settings.json").write_text("{}")
    hub = Hub()
    options = opts((str(tmp_path / "no-such-claude"),))
    try:
        with pytest.raises(WorkerError, match="could not run Claude Code"):
            hub.servers(options)
        with pytest.raises(WorkerError, match="could not run Claude Code"):
            hub.call_each([Call("echo", "echo", {})], options)
        assert hub.worker_count() == 0
    finally:
        hub.close()


def test_invalid_config_raises_a_fresh_error_each_time(home: Path) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "claude-mcp-call" / "config.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    hub = Hub()
    try:
        depths = []
        for _ in range(6):
            with pytest.raises(daemon.ConfigError, match="invalid JSON") as caught:
                hub.servers(Options())
            depths.append(len(traceback.extract_tb(caught.value.__traceback__)))
        assert len(set(depths)) == 1
        assert "invalid JSON" in str(hub.status()["config_error"])
    finally:
        hub.close()
