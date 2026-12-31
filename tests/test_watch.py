import hashlib
import hmac
import http.server
import io
import json
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from portable import has_mode

from claude_mcp_call import Answer, Call, ToolFailed, cli
from claude_mcp_call.policy import ReadOnlyPolicy
from claude_mcp_call.registry import RegistryError
from claude_mcp_call.watch import (
    EXIT_CHANGES,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_TIMEOUT,
    Built,
    Filters,
    Options,
    Watcher,
    WatchError,
    WatchFailed,
    WatchSpecError,
    batch_payload,
    build_watch,
    compile_source,
    find_recipe,
    list_recipes,
    run,
    sign,
    state_path,
    watch,
)

ROOT = Path(__file__).resolve().parent.parent
RECIPES = ROOT / "examples" / "recipes"


@dataclass
class FakeProfile:
    path: str


@dataclass
class FakeSpec:
    name: str


@dataclass
class FakeEntry:
    name: str
    profile: FakeProfile
    tools: list[FakeSpec]


def _known_tools() -> list[str]:
    """Every tool name these tests and the example recipes use: what a fake server offers by default."""
    text = Path(__file__).read_text() + "".join(p.read_text() for p in RECIPES.glob("*.json"))
    return sorted({m for pair in re.findall(r'"tool": "(\w+)"|tool="(\w+)"', text) for m in pair if m})


class FakeClient:
    """`call_each` answered by a handler; records every call. `servers` maps keys to exact names (per profile with
    "profile/key" keys); a key it lacks fails to resolve. Without it, every key resolves to `full:<key>`."""

    def __init__(self, handler: Callable[[Call], str | ToolFailed], servers: Mapping[str, str] | None = None,
                 tools: Sequence[str] | None = None):
        self.handler = handler
        self.servers = servers
        self.offered = [FakeSpec(t) for t in (tools if tools is not None else _known_tools())]
        self.calls: list[tuple[Call, float | None, bool]] = []
        self.resolved: list[tuple[str, str | None]] = []
        self.closed = False

    def call_each(self, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False) -> list[Answer | ToolFailed]:
        out: list[Answer | ToolFailed] = []
        for call in calls:
            self.calls.append((call, coalesce_ttl, exact))
            result = self.handler(call)
            out.append(result if isinstance(result, ToolFailed) else Answer(result))
        return out

    def resolve(self, key: str, *, profile: str | None = None) -> FakeEntry:
        self.resolved.append((key, profile))
        path = f"/profiles/{profile or 'default'}"
        if self.servers is None:
            return FakeEntry(f"full:{key}", FakeProfile(path), self.offered)
        name = self.servers.get(f"{profile}/{key}" if profile else key)
        if name is None:
            raise RegistryError(f"no server {key!r} in profile {profile or 'default'}")
        return FakeEntry(name, FakeProfile(path), self.offered)

    def close(self) -> None:
        self.closed = True

    def tools_called(self) -> list[str]:
        return [c.tool for c, _, _ in self.calls]


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.001)


def items_source(**extra: object) -> dict[str, object]:
    return {"server": "tracker", "tool": "list_items", "input": {}, "extract": {"format": "json", "items": "items"},
            "id": "{{id}}", "fingerprint": "{{title}}", **extra}


def keyed(table: Mapping[str, Any], name: str) -> Any:
    """A source's saved entry: keyed by its name and the route it resolved to (`name@route`)."""
    (value,) = [v for k, v in table.items() if k == name or k.startswith(f"{name}@")]
    return value


def answer(*items: Mapping[str, object]) -> str:
    return json.dumps({"items": list(items)})


# --- Diffing ------------------------------------------------------------------------------------------------


def test_first_poll_is_the_baseline_then_new_and_edited_records() -> None:
    pages = iter([answer({"id": 1, "title": "a"}), answer({"id": 1, "title": "a"}, {"id": 2, "title": "b"}),
                  answer({"id": 1, "title": "A!"}, {"id": 2, "title": "b"})])
    client = FakeClient(lambda c: next(pages))
    source = compile_source("items", items_source())
    w = Watcher([source], client=client)
    assert w.poll() == []
    (event,) = w.poll([source])
    assert (event.change, event.id, event["title"], event["source"]) == ("new", "2", "b", "items")
    assert w.poll([source]) == []  # an edit without --edits only updates the fingerprint
    call, ttl, exact = client.calls[0]
    assert call == Call("full:tracker", "list_items", {}, "/profiles/default") and ttl == 3.0 and exact


def test_edits_are_reported_with_a_deterministic_event_id() -> None:
    pages = iter([answer({"id": 1, "title": "a"}), answer({"id": 1, "title": "b"})])
    source = compile_source("items", items_source(), filters=Filters(edits=True))
    w = Watcher([source], client=FakeClient(lambda c: next(pages)))
    w.poll()
    (event,) = w.poll([source])
    assert event.change == "edited"
    again = Watcher([source], client=FakeClient(lambda c: "{}"))
    again._ensure_route(source)  # the same route: the same id
    assert event.event_id == again._event(source, {"id": 1}, "1", change="edited", fp=event_fp(event), scope=again._scope(source),
                                          emit={}).event_id


def event_fp(event: object) -> str:
    from claude_mcp_call.extract import fingerprint
    return fingerprint("b")


def test_floor_reports_records_after_the_start_even_on_the_first_poll() -> None:
    clock = Clock(100.0)
    client = FakeClient(lambda c: answer({"id": "old", "ts": "90.5", "title": "x"}, {"id": "new", "ts": "100.2", "title": "y"}))
    source = compile_source("items", items_source(cursor="{{ts}}", floor="{{epoch}}"))
    w = Watcher([source], client=client, clock=clock)
    assert [e.id for e in w.poll()] == ["new"]
    assert keyed(json.loads(json.dumps(w.state))["sources"], "items")["streams"]["main"]["cursor"] == "100.2"


def test_since_reports_existing_records_without_a_cursor() -> None:
    source = compile_source("items", items_source())
    w = Watcher([source], client=FakeClient(lambda c: answer({"id": 1, "title": "a"})), since=0)
    assert [e.id for e in w.poll()] == ["1"]


def test_cursor_reaches_the_next_poll_input_and_empty_values_are_left_out() -> None:
    client = FakeClient(lambda c: answer({"id": c.input.get("after", "0"), "ts": "5"}))
    source = compile_source("items", items_source(input={"after": "{{cursor}}", "q": "{{params.q}}", "n": 5}, cursor="{{ts}}",
                                                  params={"q": {}}))
    w = Watcher([source], client=client)
    w.poll()
    w.poll([source])
    assert [c.input for c, _, _ in client.calls] == [{"n": 5}, {"after": "5", "n": 5}]


def test_filters_where_contains_regex_and_not_self() -> None:
    rows = [{"id": i, "title": t, "author": a} for i, t, a in [(1, "deploy ok", "me"), (2, "deploy ok", "pat"),
                                                              (3, "other", "pat"), (4, "deploy #7 failed", "sam")]]
    spec = items_source(setup=[{"as": "me", "server": "tracker", "tool": "get_me", "extract": {"format": "json"}}],
                        not_self=["author != {{setup.me.name}}"], contains_field="title")

    def handler(call: Call) -> str:
        return json.dumps({"name": "me"}) if call.tool == "get_me" else answer(*rows)

    def ids(flt: Filters | None = None, include_self: bool = False) -> list[str]:
        source = compile_source("items", spec, filters=flt)
        return [e.id for e in Watcher([source], client=FakeClient(handler), since=0, include_self=include_self).poll()]

    assert ids() == ["2", "3", "4"]
    assert ids(include_self=True) == ["1", "2", "3", "4"]
    assert ids(Filters(contains=["DEPLOY"])) == ["2", "4"]
    assert ids(Filters(regex=[r"#\d+ failed"])) == ["4"]
    assert ids(Filters(where=["author = pat"])) == ["2", "3"]


def test_setup_runs_in_waves_and_refreshes() -> None:
    clock = Clock(0.0)
    seen: list[str] = []

    def handler(call: Call) -> str:
        seen.append(f"{call.tool}:{json.dumps(call.input, sort_keys=True)}")
        if call.tool == "whoami":
            return json.dumps({"uid": "U1"})
        if call.tool == "list_groups":
            return json.dumps([{"gid": f"g-{call.input['owner']}"}])
        return answer()

    source = compile_source("items", items_source(input={"g": "{{setup.groups.0.gid}}"}, setup=[
        {"as": "me", "server": "tracker", "tool": "whoami", "extract": {"format": "json"}},
        {"as": "groups", "server": "tracker", "tool": "list_groups", "input": {"owner": "{{setup.me.uid}}"}, "many": True,
         "refresh_every": 60, "extract": {"format": "json"}}]))
    w = Watcher([source], client=FakeClient(handler), clock=clock)
    w.poll()
    clock.now = 30
    w.poll([source])
    clock.now = 61
    w.poll([source])
    assert seen == ['whoami:{}', 'list_groups:{"owner": "U1"}', 'list_items:{"g": "g-U1"}', 'list_items:{"g": "g-U1"}',
                    'list_groups:{"owner": "U1"}', 'list_items:{"g": "g-U1"}']


def test_setup_that_finds_nothing_is_a_failure() -> None:
    source = compile_source("items", items_source(setup=[{"as": "me", "server": "tracker", "tool": "whoami",
                                                          "extract": {"format": "json", "items": "nope"}}]))
    w = Watcher([source], client=FakeClient(lambda c: "{}"), max_failures=1)
    with pytest.raises(WatchError, match="setup me found nothing"):
        w.poll()


def test_foreach_reads_each_item_with_its_own_cursor_and_dedupes_items() -> None:
    def handler(call: Call) -> str:
        if call.tool == "list_active":
            return json.dumps([{"room": "r1"}, {"room": "r2"}, {"room": "r1"}])
        room = str(call.input["room"])
        return answer({"id": f"{room}:1", "ts": "1" if room == "r1" else "2", "title": room})

    source = compile_source("items", items_source(
        setup=[{"as": "rooms", "many": True, "server": "tracker", "tool": "list_active", "extract": {"format": "json"}}],
        poll={"server": "tracker", "tool": "read_room", "foreach": "setup.rooms", "key": "{{item.room}}",
              "input": {"room": "{{item.room}}", "after": "{{cursor}}"}},
        cursor="{{ts}}", emit={"room": "{{item.room}}"}))
    client = FakeClient(handler)
    w = Watcher([source], client=client, since=0)
    events = w.poll()
    assert sorted((e.id, e["room"]) for e in events) == [("r1:1", "r1"), ("r2:1", "r2")]
    w.poll([source])
    reads = [c.input for c, _, _ in client.calls if c.tool == "read_room"]
    assert reads == [{"room": "r1"}, {"room": "r2"}, {"room": "r1", "after": "1"}, {"room": "r2", "after": "2"}]


def fanout_spec(**fan: object) -> dict[str, object]:
    return items_source(cursor="{{ts}}", floor="{{epoch}}", fanout={
        "when": ["replies > 0"], "trigger": "{{replies}}", "server": "tracker", "tool": "read_replies",
        "input": {"parent": "{{parent.id}}", "after": "{{cursor or floor}}"}, "id": "{{rid}}",
        "emit": {"parent_id": "{{parent.id}}"}, **fan})


def test_fanout_reads_a_parent_when_its_trigger_changes() -> None:
    clock = Clock(100.0)
    state = {"replies": 0, "list": [{"rid": "r-old", "ts": "50"}]}

    def handler(call: Call) -> str:
        if call.tool == "list_items":
            return answer({"id": "p", "ts": "40", "title": "parent", "replies": state["replies"]})
        return json.dumps({"items": state["list"]})

    client = FakeClient(handler)
    source = compile_source("items", fanout_spec())
    w = Watcher([source], client=client, clock=clock)
    assert w.poll() == [] and "read_replies" not in client.tools_called()
    state["replies"] = 1
    state["list"] = [{"rid": "r-old", "ts": "50"}, {"rid": "r-new", "ts": "101"}]
    clock.now = 110
    (event,) = w.poll([source])
    assert (event.id, event["parent_id"]) == ("r-new", "p")
    assert client.calls[-1][0].input == {"parent": "p", "after": "100"}
    assert w.poll([source]) == [] and client.tools_called().count("read_replies") == 1  # trigger unchanged: no read
    state["replies"] = 2
    state["list"] = [{"rid": "r-new", "ts": "101"}, {"rid": "r-3", "ts": "105"}]
    (event,) = w.poll([source])
    assert event.id == "r-3" and client.calls[-1][0].input == {"parent": "p", "after": "101"}


def test_fanout_failure_is_retried_and_prime_reads_at_first_sight() -> None:
    fail = {"on": True}

    def handler(call: Call) -> str | ToolFailed:
        if call.tool == "list_items":
            return answer({"id": "p", "ts": "1", "replies": 1})
        if fail["on"]:
            return ToolFailed(call, "boom")
        return json.dumps({"items": [{"rid": "c1"}]})

    logs: list[str] = []
    client = FakeClient(handler)
    source = compile_source("items", items_source(fanout={"trigger": "{{replies}}", "prime": True, "server": "tracker",
                                                          "tool": "read_replies", "id": "{{rid}}"}))
    w = Watcher([source], client=client, say=logs.append)
    assert w.poll() == [] and any("fanout read for p failed" in line for line in logs)
    assert "items: partial read failed (1/3): boom" in logs[-1]
    fail["on"] = False
    assert w.poll([source]) == []  # the retried prime read is a baseline
    assert client.tools_called().count("read_replies") == 2


def test_pagination_follows_cursors_up_to_max_pages() -> None:
    def handler(call: Call) -> str:
        page = int(str(call.input.get("cursor", "0")))
        return json.dumps({"items": [{"id": page}], "next": str(page + 1)})

    source = compile_source("items", items_source(paginate={"param": "cursor", "cursor_path": "next", "max_pages": 3}))
    client = FakeClient(handler)
    w = Watcher([source], client=client, since=0)
    assert [e.id for e in w.poll()] == ["0", "1", "2"]


def test_parser_cmd_and_python_parser() -> None:
    source = compile_source("items", {"server": "s", "tool": "read_t", "parser_cmd": "tr a-z A-Z", "extract": {"format": "text"}})
    (event,) = Watcher([source], client=FakeClient(lambda c: "hello"), since=0).poll()
    assert event["text"] == "HELLO"
    parsed = compile_source("items", {"server": "s", "tool": "read_t", "id": "{{n}}"},
                            filters=Filters(parser=lambda text: [{"n": n} for n in text.split(",")]))
    assert [e.id for e in Watcher([parsed], client=FakeClient(lambda c: "a,b"), since=0).poll()] == ["a", "b"]


def test_text_format_reports_changes_of_the_whole_answer() -> None:
    pages = iter(["Deploying...", "Deploying...", "Deploy complete"])
    source = compile_source("page", {"server": "browser", "tool": "get_page_text", "extract": {"format": "text"}},
                            filters=Filters(contains=["deploy complete"]))
    w = Watcher([source], client=FakeClient(lambda c: next(pages)))
    assert w.poll() == [] and w.poll([source]) == []
    (event,) = w.poll([source])
    assert (event.change, event["text"]) == ("edited", "Deploy complete")


def test_resource_watch_reads_the_resolved_server() -> None:
    client = FakeClient(lambda c: "v1")
    source = compile_source("res", {"resource": {"server": "docs", "uri": "file:///{{params.name}}"},
                                    "params": {"name": {"default": "a.md"}},
                                    "extract": {"format": "text"}})
    Watcher([source], client=client).poll()
    assert client.calls[0][0] == Call("", "ReadMcpResourceTool", {"uri": "file:///a.md", "server": "full:docs"}, "/profiles/default")


# --- Policy, failures, rate limits -------------------------------------------------------------------------


def test_only_positive_reads_run_from_a_watch() -> None:
    """A watch repeats its calls, so read-only mode is always on: writes, actions and unrecognized names (even
    `mark_as_read`, which reads like a read) never run; an explicit read_only.allow entry permits a real read."""
    client = FakeClient(lambda c: "{}", tools=["send_message", "mailbox_search", "mark_as_read"])
    for tool in ("send_message", "mailbox_search", "mark_as_read"):
        for policy in (None, ReadOnlyPolicy(enabled=False)):
            with pytest.raises(WatchSpecError, match="not a known read"):
                Watcher([compile_source("x", {"server": "chat", "tool": tool})], client=client, policy=policy).poll()
    assert client.calls == []
    unknown = compile_source("x", {"server": "chat", "tool": "mailbox_search"})
    Watcher([unknown], client=client, policy=ReadOnlyPolicy(enabled=False, allow=("mailbox_search",))).poll()
    assert [c.tool for c, _, _ in client.calls] == ["mailbox_search"]


def test_fail_fast_after_max_failures_and_success_resets() -> None:
    results = iter([ToolFailed(Call("s", "t", {}), "nope"), answer(), ToolFailed(Call("s", "t", {}), "nope"),
                    ToolFailed(Call("s", "t", {}), "still nope")])
    logs: list[str] = []
    source = compile_source("items", items_source())
    w = Watcher([source], client=FakeClient(lambda c: next(results)), max_failures=2, say=logs.append)
    w.poll()
    w.poll([source])
    w.poll([source])
    with pytest.raises(WatchError, match="2 failed reads in a row: still nope"):
        w.poll([source])
    assert "read failed (1/2): nope" in logs[0]


def test_rate_limits_back_off_instead_of_failing() -> None:
    clock = Clock(0.0)
    source = compile_source("items", items_source())
    w = Watcher([source], client=FakeClient(lambda c: ToolFailed(c, "HTTP 429 Too Many Requests")), max_failures=1, clock=clock)
    w.poll()
    assert w.backoff == 60.0 and w.next_due() == 60.0
    w.poll([source])
    assert w.backoff == 120.0
    for _ in range(2):
        w.poll([source])
    with pytest.raises(WatchError, match="rate limited 5 times"):
        w.poll([source])


def test_a_lost_daemon_fails_the_batch_not_the_process() -> None:
    class Broken(FakeClient):
        def call_each(self, calls: Sequence[Call], *, coalesce_ttl: float | None = None, exact: bool = False) -> list[Answer | ToolFailed]:
            raise OSError("socket closed")

    logs: list[str] = []
    w = Watcher([compile_source("items", items_source())], client=Broken(lambda c: ""), say=logs.append)
    w.poll()
    assert "OSError: socket closed" in logs[0]


# --- Params and recipes ---------------------------------------------------------------------------------------


def test_params_regex_required_unknown_and_param_filters() -> None:
    spec = {"server": "s", "tool": "t", "params": {
        "url": {"regex": r"/(?P<room>\w+)/p(?P<a>\d+)"}, "room": {}, "only": {"where": "kind in {{params.only}}"},
        "need": {"required": True, "description": "a thing"}}}
    source = compile_source("x", spec, {"url": "https://x/R1/p42", "need": "y", "only": "a,b"})
    assert source.params == {"url": "https://x/R1/p42", "room": "R1", "only": "a,b", "need": "y", "a": "42"}
    assert [w.text for w in source.where] == ["kind in {{params.only}}"]
    assert compile_source("x", spec, {"url": "https://x/R1/p42", "room": "R9", "need": "y"}).params["room"] == "R9"
    with pytest.raises(WatchSpecError, match=r"needs parameter need=\.\.\. \(a thing\)"):
        compile_source("x", spec, {})
    with pytest.raises(WatchSpecError, match="unknown parameter"):
        compile_source("x", spec, {"need": "y", "bogus": 1})
    with pytest.raises(WatchSpecError, match="does not match"):
        compile_source("x", spec, {"need": "y", "url": "nope"})
    with pytest.raises(WatchSpecError, match="unknown keys"):
        compile_source("x", {"server": "s", "tool": "t", "pol": {}})


def test_recipe_files_dirs_and_named_watches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "solo.json").write_text(json.dumps(items_source(description="one recipe")))
    (mine / "pack.json").write_text(json.dumps({"recipes": {"a": items_source(), "b": items_source()}}))
    (mine / "broken.json").write_text("{nope")
    monkeypatch.setenv("CMCP_RECIPES_PATH", str(mine))
    found = list_recipes()
    assert {"solo", "a", "b", "slack-thread", "m365-mail"} <= set(found)
    assert find_recipe("@solo")["description"] == "one recipe"
    assert find_recipe("a", mine / "pack.json")["name"] == "a"
    with pytest.raises(WatchSpecError, match="several recipes"):
        find_recipe("", mine / "pack.json")
    with pytest.raises(WatchSpecError, match="no recipe named"):
        find_recipe("@nope")
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {
        "radar": {"interval": 30, "contains": ["x"], "sources": {"one": {"recipe": "solo", "where": ["id > 1"]},
                                                                  "two": items_source(tool="list_other")}},
        "single": {"recipe": "a", "follow": True, "cooldown": "1m", "webhook_secret": "${SECRET:-dflt}"}}})
    built = build_watch(name="radar", config=config)
    assert [s.name for s in built.sources] == ["one", "two"] and built.interval == 30
    assert built.sources[0].contains == ["x"] and [w.text for w in built.sources[0].where] == ["id > 1"]
    single = build_watch(name="single", config=config, overrides={"cooldown": 5})
    assert single.options.follow and single.options.cooldown == 5 and single.options.webhook_secret == "dflt"
    with pytest.raises(WatchSpecError, match="no watch named"):
        build_watch(name="nope", config=config)


def test_example_recipes_compile() -> None:
    samples = {"url": "https://acme.slack.com/archives/C123/p1796220616163369", "channel": "C123", "query": "x", "tab": "1"}
    for name, (path, recipe) in list_recipes(env={"HOME": "/nonexistent"}).items():
        if path.parent != RECIPES:
            continue
        declared = recipe.get("params")
        params = {k: v for k, v in samples.items() if isinstance(declared, dict) and k in declared}
        source = compile_source(name, {k: v for k, v in recipe.items() if k != "name"}, params)
        assert source.poll.tool and source.id, name
    radar = json.loads((RECIPES / "radar.example.json").read_text())
    assert set(radar["watches"]["radar"]["sources"])


# Real answer shapes of a chat server's tools (anonymized), checked against the example recipe's extract specs.
THREAD = ("Channel: DM (D0123ABCD)\nParticipants: Pat Doe (ID: U0PAT)\n\n=== THREAD PARENT MESSAGE ===\n"
          "From: Pat Doe <pat@example.com> (U0PAT)\nTime: 2026-12-19 04:42:58 IST\nMessage TS: 1797648178.143759\n"
          "> parent text\n> Thread: 1 replies (latest: 2026-12-19 04:43:02 IST)\n\n=== THREAD REPLIES (1 of 1 replies) ===\n\n"
          "--- Reply 1 of 1 ---\nFrom: Sam Roe <sam@example.com> (U0SAM)\nTime: 2026-12-19 04:43:02 IST\n"
          "Message TS: 1797648182.210519\n> the answer\n> *Sent using* app\n")
SEARCH = ("# Search Results for: \n\n## Messages (1 results)\n### Result 1 of 1\nChannel: DM (ID: D0123ABCD)\n"
          "Participants: Pat Doe (ID: U0PAT), Sam Roe (ID: U0SAM)\nFrom: Sam Roe <sam@example.com> (ID: U0SAM) \n"
          "Time: 2026-12-18 14:45:32 IST\nMessage_ts: 1797597932.171299\n"
          "Permalink: [link](https://acme.slack.com/archives/D0123ABCD/p1797597932171299?thread_ts=1797597000.000100&cid=D0123ABCD)\n"
          "Text: \n> hello\n> world\n\n---\n\n")
REACTIONS = "Reactions on message:\n\n:eyes: \u00d7 2 — Pat Doe (U0PAT), Sam Roe (U0SAM)\n:white_check_mark: \u00d7 1 — Sam Roe (U0SAM)"


def spec_of(recipe: dict[str, object]) -> dict[str, object]:
    spec = recipe["extract"]
    assert isinstance(spec, dict)
    return spec


def test_example_chat_recipes_read_real_answer_shapes() -> None:
    from claude_mcp_call.extract import extract

    thread = find_recipe("slack-thread", RECIPES / "slack.json")
    (reply,) = [r for r in extract(json.dumps({"messages": THREAD}), spec_of(thread)) if r.get("ts")]
    assert (reply["ts"], reply["author"], reply["author_id"], reply["channel_id"]) == ("1797648182.210519", "Sam Roe", "U0SAM", "D0123ABCD")
    assert reply["text"] == "the answer\n*Sent using* app"
    mentions = find_recipe("slack-mentions", RECIPES / "slack.json")
    (hit,) = [r for r in extract(json.dumps({"results": SEARCH}), spec_of(mentions)) if r.get("ts")]
    assert (hit["channel_id"], hit["author_id"], hit["thread_ts"], hit["host"], hit["text"]) == (
        "D0123ABCD", "U0SAM", "1797597000.000100", "acme.slack.com", "hello\nworld")
    reactions = find_recipe("slack-reactions", RECIPES / "slack.json")
    got = [(r["emoji"], r["user_id"]) for r in extract(json.dumps({"result": REACTIONS}), spec_of(reactions))]
    assert got == [("eyes", "U0PAT"), ("eyes", "U0SAM"), ("white_check_mark", "U0SAM")]


def test_reaction_recipe_end_to_end_with_emoji_param_and_not_self() -> None:
    state = {"text": "Reactions on message:\n\n:eyes: \u00d7 1 — Pat Doe (U0PAT)"}

    def handler(call: Call) -> str:
        if call.tool == "slack_read_user_profile":
            return json.dumps({"result": "User ID: U0ME\nReal Name: Me\n"})
        return json.dumps({"result": state["text"]})

    built = build_watch(recipe="slack-reactions", recipe_file=str(RECIPES / "slack.json"),
                        params={"url": "https://acme.slack.com/archives/C123/p1796220616163369", "emoji": "white_check_mark"})
    client = FakeClient(handler)
    w = Watcher(built.sources, client=client)
    assert w.poll() == []
    state["text"] += "\n:white_check_mark: \u00d7 2 — Me (U0ME), Sam Roe (U0SAM)\n:+1: \u00d7 1 — Sam Roe (U0SAM)"
    (event,) = w.poll(built.sources)
    got = (event["emoji"], event["author_id"], event["ts"], event["kind"])
    assert got == ("white_check_mark", "U0SAM", "1796220616.163369", "reaction")
    assert client.calls[-1][0].input == {"channel_id": "C123", "message_ts": "1796220616.163369"}


# --- run(): modes, state and actions --------------------------------------------------------------------------


def built_items(pages: Iterator[str], options: Options | None = None) -> tuple[Built, FakeClient]:
    client = FakeClient(lambda c: next(pages))
    built = build_watch(spec={"name": "items", **items_source()}, options=options or Options())
    return built, client


def run_it(built: Built, client: FakeClient, clock: Clock | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    clock = clock or Clock()
    code = run(built, client=client, out=out, err=err, clock=clock, sleep=clock.sleep)
    return code, out.getvalue(), err.getvalue()


def test_wait_mode_prints_the_first_batch_and_exits_0() -> None:
    pages = iter([answer({"id": 1}), answer({"id": 1}), answer({"id": 1}, {"id": 2, "title": "hi"})])
    code, out, err = run_it(*built_items(pages))
    assert code == EXIT_OK
    (event,) = json.loads(out)
    assert event["key"] == "2" and event["title"] == "hi" and event["watch"] == "items"
    assert "items: watching items every 10s (no model calls)" in err


def test_timeout_exits_3() -> None:
    clock = Clock()
    pages = iter([answer()] * 100)
    built, client = built_items(pages, Options(timeout=25))
    code, out, err = run_it(built, client, clock)
    assert code == EXIT_TIMEOUT and out == "" and "timeout with no match" in err
    assert len(client.calls) == 3


def test_failing_source_exits_1() -> None:
    pages: Iterator[str] = iter([])
    built, _ = built_items(pages, Options(max_failures=2))
    client = FakeClient(lambda c: ToolFailed(c, "channel_not_found"))
    code, _, err = run_it(built, client)
    assert code == EXIT_FAILED
    assert "failed (2/2)" in err


def test_once_keeps_state_and_exit_nonzero_on_changes(tmp_path: Path) -> None:
    state = tmp_path / "s.json"
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2}), ToolFailed(Call("s", "t", {}), "down"), answer({"id": 1}, {"id": 2})])
    client = FakeClient(lambda c: next(pages))
    built = build_watch(spec={"name": "items", **items_source()}, options=Options(once=True, state=state, exit_nonzero_on_changes=True))
    assert run_it(built, client)[:2] == (EXIT_OK, "[]\n")
    code, out, _ = run_it(built, client)
    assert code == EXIT_CHANGES and [e["key"] for e in json.loads(out)] == ["2"]
    def kept() -> object:
        data = json.loads(state.read_text())
        return data["sources"], data["seen"]

    saved = kept()
    code, _, err = run_it(built, client)
    assert code == EXIT_FAILED and kept() == saved and "every source failed; the saved state is unchanged" in err
    assert run_it(built, client)[:2] == (EXIT_OK, "[]\n")
    assert has_mode(state, 0o600)


class Hook:
    def __init__(self, fail_first: int = 0):
        self.posts: list[tuple[dict[str, str], bytes]] = []
        self.fail = fail_first
        hook = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if hook.fail > 0:
                    hook.fail -= 1
                    self.send_response(500)
                else:
                    hook.posts.append((dict(self.headers), body))
                    self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"

    def close(self) -> None:
        self.server.shutdown()


def test_follow_streams_batches_runs_actions_and_resumes_without_repeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOOK_SECRET", "s3cret")
    hook = Hook(fail_first=1)
    exec_out = tmp_path / "exec.jsonl"
    state = tmp_path / "state.json"
    rows: list[dict[str, object]] = [{"id": 1}]

    def handler(call: Call) -> str:
        return answer(*rows)

    clock = Clock()
    polls = {"n": 0}

    def sleep(seconds: float) -> None:
        polls["n"] += 1
        clock.sleep(seconds)
        if polls["n"] == 1:
            rows.append({"id": 2, "title": "two"})
        if polls["n"] >= 4:
            raise KeyboardInterrupt

    options = Options(follow=True, state=state, exec=f"cat >> {exec_out}", webhook=hook.url, webhook_secret="${HOOK_SECRET}")
    try:
        built = build_watch(spec={"name": "items", **items_source()}, options=options)
        out, err = io.StringIO(), io.StringIO()
        assert run(built, client=FakeClient(handler), out=out, err=err, clock=clock, sleep=sleep) == EXIT_OK
        (line,) = out.getvalue().splitlines()
        batch = json.loads(line)
        assert batch["count"] == 1 and batch["events"][0]["key"] == "2" and batch["watch"] == "items"
        assert len(exec_out.read_text().splitlines()) == 1  # exec ran once; only the webhook is retried
        (headers, body), = hook.posts  # the first POST failed (500) and was retried on the next poll
        assert headers["X-Watch-Signature"] == "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        assert headers["X-Watch-Event-Id"] == batch["event_id"] == json.loads(body)["event_id"]
        assert json.loads(state.read_text())["outbox"]["webhook"]["events"] == []
        polls["n"] = 2  # a restart: the saved state stops a repeat
        out2 = io.StringIO()
        assert run(built, client=FakeClient(handler), out=out2, err=io.StringIO(), clock=clock, sleep=sleep) == EXIT_OK
        assert out2.getvalue() == "" and len(hook.posts) == 1
    finally:
        hook.close()


def test_webhook_signature_and_batch_ids_are_deterministic() -> None:
    assert sign("k", b"body") == "sha256=" + hmac.new(b"k", b"body", hashlib.sha256).hexdigest()
    source = compile_source("items", items_source())
    w = Watcher([source], client=FakeClient(lambda c: answer({"id": 1})), since=0)
    events = w.poll()
    assert batch_payload(events)["event_id"] == batch_payload(list(reversed(events)))["event_id"]


def test_state_path_is_under_xdg_state_home(tmp_path: Path) -> None:
    assert state_path("my watch/x", {"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "claude-mcp-call" / "watches" / "my-watch-x.json"


def test_python_watch_generator_once_and_timeout(tmp_path: Path) -> None:
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2})])
    client = FakeClient(lambda c: next(pages))
    state = tmp_path / "py.json"
    (first,) = list(watch("tracker", "list_items", extract={"format": "json", "items": "items"}, once=True, state=state, client=client))
    assert first == []
    (second,) = list(watch("tracker", "list_items", extract={"format": "json", "items": "items"}, once=True, state=state, client=client))
    assert [e.id for e in second] == ["2"] and second[0]["id"] == 2
    quiet = FakeClient(lambda c: answer())
    assert list(watch("tracker", "list_items", extract={"items": "items"}, timeout=0.05, interval=0.01, client=quiet)) == []


# --- The command line ------------------------------------------------------------------------------------------


def cmcp(*argv: str, client: FakeClient | None = None, monkeypatch: pytest.MonkeyPatch | None = None) -> tuple[int, str, str]:
    if client is not None and monkeypatch is not None:
        monkeypatch.setattr(cli.Context, "client", lambda self, builtin=(): client)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), stdout=out, stderr=err, stdin=io.StringIO(""))
    return code, out.getvalue(), err.getvalue()


def test_cli_watch_recipe_named_and_usage_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config" / "claude-mcp-call" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"watches": {"inbox": {**items_source(), "once": True, "state": str(tmp_path / "inbox.json")}}}))
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2})])
    client = FakeClient(lambda c: next(pages))
    assert cmcp("watch", "inbox", client=client, monkeypatch=monkeypatch)[:2] == (0, "[]\n")
    code, out, _ = cmcp("watch", "inbox", "--exit-nonzero-on-changes", client=client, monkeypatch=monkeypatch)
    assert code == EXIT_CHANGES and json.loads(out)[0]["key"] == "2"
    code, out, _ = cmcp("watch", "--list", client=client, monkeypatch=monkeypatch)
    names = [r["name"] for r in json.loads(out)]
    assert "@slack-thread" in names and "inbox" in names
    assert cmcp("watch", client=client, monkeypatch=monkeypatch)[0] == 2
    code, _, err = cmcp("watch", "@slack-thread", "bogus=1", client=client, monkeypatch=monkeypatch)
    assert code == 2 and "unknown parameter" in err
    code, _, err = cmcp("watch", "@chrome-page-text", client=client, monkeypatch=monkeypatch)
    assert code == 2 and "needs parameter tab" in err
    code, _, err = cmcp("watch", "inbox", "--follow", "--once", client=client, monkeypatch=monkeypatch)
    assert code == 2 and "cannot be used together" in err


def test_cli_watch_recipe_wait_mode_with_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"n": 0}

    def handler(call: Call) -> str:
        if call.tool == "slack_read_user_profile":
            return json.dumps({"result": "User ID: U0ME\n"})
        state["n"] += 1
        replies = "" if state["n"] == 1 else ("--- Reply 1 of 2 ---\nFrom: Sam (U0SAM)\nTime: t\nMessage TS: 1900000000.000001\n> nope\n\n"
                                              "--- Reply 2 of 2 ---\nFrom: Sam (U0SAM)\nTime: t\n"
                                              "Message TS: 1900000000.000002\n> approved!\n")
        return json.dumps({"messages": "Channel: #ops (C123)\n\n=== THREAD PARENT MESSAGE ===\nFrom: Me (U0ME)\nTime: t\n"
                                       "Message TS: 1796220616.163369\n> question\n\n" + replies})

    monkeypatch.setattr("time.sleep", lambda s: None)
    code, out, _ = cmcp("watch", "@slack-thread", "url=https://acme.slack.com/archives/C123/p1796220616163369", "--contains",
                        "APPROVED", "--interval", "0", client=FakeClient(handler), monkeypatch=monkeypatch)
    assert code == 0
    (event,) = json.loads(out)
    got = (event["ts"], event["thread_ts"], event["author_id"], event["kind"])
    assert got == ("1900000000.000002", "1796220616.163369", "U0SAM", "thread")
    assert event["permalink"] == "https://acme.slack.com/archives/C123/p1900000000000002?thread_ts=1796220616.163369&cid=C123"


def test_cli_adhoc_watch_types_input_from_the_schema(home_with_fake: Path) -> None:
    write_config({"read_only": {"allow": ["echo"]}})  # the fake server's `echo` is not a known read name
    code, out, err = cmcp("--no-daemon", "watch", "echo", "echo", "text=hi", "--format", "text", "--initial", "--timeout", "30")
    assert code == 0, err
    (event,) = json.loads(out)
    assert "hi" in str(event["text"])


@pytest.fixture
def home_with_fake(isolated_home: Path, fake_claude: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> Path:
    (isolated_home / ".claude").mkdir()
    monkeypatch.setenv("CMCP_CLAUDE", " ".join(fake_claude))
    return isolated_home


def test_core_package_has_no_vendor_names() -> None:
    """Invariant: the package is generic. Vendors live only in examples/recipes and tests."""
    vendor = re.compile(r"slack|jira|atlassian|m365|microsoft|outlook|teams|grafana|qlik|confluence|notion", re.IGNORECASE)
    hits = [f"{p.name}:{n}: {line.strip()}" for p in sorted((ROOT / "src" / "claude_mcp_call").glob("*.py"))
            for n, line in enumerate(p.read_text().splitlines(), 1) if vendor.search(line)]
    assert hits == []


def test_config_schema_covers_every_watch_key_and_the_radar_example() -> None:
    from claude_mcp_call.config import TOP_LEVEL_KEYS
    from claude_mcp_call.watch import SOURCE_KEYS, WATCH_OPTION_KEYS

    schema = json.loads((ROOT / "config.schema.json").read_text())
    assert set(schema["properties"]) == set(TOP_LEVEL_KEYS)
    watch_keys = set(schema["$defs"]["watch"]["properties"])
    assert SOURCE_KEYS - {"name"} <= watch_keys and watch_keys >= WATCH_OPTION_KEYS
    radar = json.loads((RECIPES / "radar.example.json").read_text())
    for key in radar["watches"]["radar"]:
        assert key in watch_keys
    formula = (ROOT / ".homebrew" / "claude-mcp-call.rb").read_text()
    assert '-P -m claude_mcp_call' in formula and "%w[claude-mcp-call cmcp]" in formula


# --- Review round 1: authorization, profiles, state identity, durability and failure handling ---------------------


def test_resource_tools_need_a_resolved_server_and_are_checked_against_it() -> None:
    client = FakeClient(lambda c: "[]", servers={"docs": "exact:docs"})
    unscoped = compile_source("r", {"server": "", "tool": "ListMcpResourcesTool"})
    with pytest.raises(WatchSpecError, match="needs a server"):
        Watcher([unscoped], client=client, strict=True, policy=ReadOnlyPolicy()).poll()
    scoped = compile_source("r", {"server": "", "tool": "ListMcpResourcesTool", "input": {"server": "docs"}})
    denied = ReadOnlyPolicy(deny=("exact:docs/ListMcpResourcesTool",))
    with pytest.raises(WatchSpecError, match="not a known read"):
        Watcher([scoped], client=client, strict=True, policy=denied).poll()
    reader = compile_source("r", {"resource": {"server": "docs", "uri": "file:///a"}})
    with pytest.raises(WatchSpecError, match="not a known read"):
        Watcher([reader], client=client, policy=ReadOnlyPolicy(deny=("exact:docs/ReadMcpResourceTool",))).poll()
    assert client.calls == []
    Watcher([scoped], client=client, strict=True, policy=ReadOnlyPolicy()).poll()
    assert client.calls[-1][0] == Call("", "ListMcpResourcesTool", {"server": "exact:docs"}, "/profiles/default")
    assert client.calls[-1][2] is True


@pytest.mark.parametrize("spec", [
    {"server": "chat", "tool": "read_channel", "resource": {"server": "chat", "uri": "file:///a"}},
    {"server": "other", "resource": {"server": "chat", "uri": "file:///a"}},
    {"resource": {"server": "chat", "uri": "file:///a"}, "input": {"uri": "x"}},
    {"server": "chat", "tool": "ReadMcpResourceTool", "input": {"server": "other", "uri": "x"}},
    {"resource": {"server": "", "uri": "file:///a"}},
])
def test_mixed_tool_and_resource_specs_are_refused(spec: dict[str, object]) -> None:
    with pytest.raises(WatchSpecError):
        compile_source("r", spec)


def test_calls_resolve_in_the_source_profile_and_deny_applies_to_the_exact_server() -> None:
    client = FakeClient(lambda c: answer(), servers={"default/who": "exact:srv", "work/who": "exact:work-srv"})
    source = compile_source("s", {"server": "who", "tool": "whoami", "profile": "default"})
    with pytest.raises(WatchSpecError, match="not a known read"):
        Watcher([source], client=client, policy=ReadOnlyPolicy(deny=("exact:srv/whoami",))).poll()
    assert client.calls == [] and client.resolved == [("who", "default")]
    work = compile_source("s", {"server": "who", "tool": "whoami", "profile": "work"})
    Watcher([work], client=client, policy=ReadOnlyPolicy(deny=("exact:srv/whoami",))).poll()
    assert client.calls == [(Call("exact:work-srv", "whoami", {}, "/profiles/work"), 3.0, True)]


def test_a_source_profile_reaches_setup_poll_and_fanout_unless_a_step_names_its_own() -> None:
    recipe = items_source(setup=[{"as": "me", "server": "tracker", "tool": "whoami"},
                                 {"as": "other", "server": "tracker", "tool": "whoami", "profile": "personal"}],
                          fanout={"server": "tracker", "tool": "read_replies", "trigger": "{{x}}"})
    source = compile_source("s", {**recipe, "profile": "work"})
    assert [s.call.profile for s in source.setup] == ["work", "personal"]
    assert source.poll.profile == "work" and source.fanout is not None and source.fanout.call.profile == "work"
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {"w": {"recipe": "slack-channel", "params": {"channel": "C1"}, "profile": "work"}}})
    built = build_watch(name="w", config=config)
    (channel,) = built.sources
    assert channel.poll.profile == "work" and channel.setup[0].call.profile == "work"
    assert channel.fanout is not None and channel.fanout.call.profile == "work"


def test_state_files_and_saved_deliveries_are_bound_to_their_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    one = build_watch(recipe="chrome-page-text", recipe_file=str(RECIPES / "chrome.json"), params={"tab": "1"})
    two = build_watch(recipe="chrome-page-text", recipe_file=str(RECIPES / "chrome.json"), params={"tab": "2"})
    assert one.identity != two.identity and one.state_name != two.state_name
    assert one.state_name.startswith("chrome-page-text-")
    from claude_mcp_call.config import parse_config

    named = build_watch(name="n", config=parse_config({"watches": {"n": items_source()}}))
    assert named.state_name == "n"
    assert build_watch(name="n", config=parse_config({"watches": {"n": items_source(params={"q": {}})}}),
                       params={"q": "x"}).state_name != "n"
    # A saved webhook delivery for one URL is never sent to another.
    hook = Hook()
    state = tmp_path / "shared.json"
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2})])
    first = build_watch(spec={"name": "items", **items_source()},
                        options=Options(once=True, state=state, webhook="http://127.0.0.1:9/unreachable"))
    try:
        with monkeypatch.context() as m:
            m.setattr(time, "sleep", lambda s: None)
            run_it(first, FakeClient(lambda c: next(pages)))
            run_it(first, FakeClient(lambda c: next(pages)))
        assert len(json.loads(state.read_text())["outbox"]["webhook"]["events"]) == 1
        second = build_watch(spec={"name": "items", **items_source()},
                             options=Options(once=True, state=state, webhook=hook.url))
        code, _, err = run_it(second, FakeClient(lambda c: answer({"id": 1}, {"id": 2})))
        assert code == EXIT_OK and hook.posts == [] and "dropping 1 saved webhook delivery" in err
        other = build_watch(spec={"name": "items", **items_source(input={"q": "other"})},
                            options=Options(once=True, state=state, webhook=hook.url))
        code, _, err = run_it(other, FakeClient(lambda c: answer({"id": 1}, {"id": 2})))
        assert "holds the state of another watch" in err and hook.posts == []
    finally:
        hook.close()


class Interrupt(io.StringIO):
    """Output that is interrupted on its first write."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = True

    def write(self, text: str) -> int:
        if self.armed:
            self.armed = False
            raise KeyboardInterrupt
        return super().write(text)


def test_follow_keeps_owed_deliveries_when_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hook = Hook()
    state = tmp_path / "f.json"
    rows: list[dict[str, object]] = [{"id": 1}]
    clock = Clock()
    stop_after = {"n": 1}

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        rows.append({"id": len(rows) + 1})
        stop_after["n"] -= 1
        if stop_after["n"] < 0:
            raise KeyboardInterrupt

    built = build_watch(spec={"name": "items", **items_source()}, options=Options(follow=True, state=state, webhook=hook.url))
    try:
        # The output is interrupted right after the new ids were saved: the webhook is still owed and sent later.
        assert run(built, client=FakeClient(lambda c: answer(*rows)), out=Interrupt(), err=io.StringIO(), clock=clock,
                   sleep=sleep) == EXIT_OK
        assert hook.posts == [] and len(json.loads(state.read_text())["outbox"]["webhook"]["events"]) == 1
        stop_after["n"] = 0
        out = io.StringIO()
        assert run(built, client=FakeClient(lambda c: answer(*rows)), out=out, err=io.StringIO(), clock=clock, sleep=sleep) == 0
        assert [json.loads(body)["events"][0]["key"] for _, body in hook.posts] == ["2"]
    finally:
        hook.close()

    # --exec is taken out of the outbox before it runs: an interrupted exec is never repeated.
    ran: list[str] = []

    def interrupted_exec(*args: object, **kwargs: object) -> object:
        ran.append(str(kwargs.get("input")))
        raise KeyboardInterrupt

    exec_state = tmp_path / "e.json"
    rows[:] = [{"id": 1}]
    stop_after["n"] = 1
    built = build_watch(spec={"name": "items", **items_source()}, options=Options(follow=True, state=exec_state, exec="true"))
    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", interrupted_exec)
        assert run(built, client=FakeClient(lambda c: answer(*rows)), out=io.StringIO(), err=io.StringIO(), clock=clock,
                   sleep=sleep) == EXIT_OK
    assert len(ran) == 1 and json.loads(exec_state.read_text())["outbox"]["exec"]["events"] == []
    stop_after["n"] = 0
    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", interrupted_exec)
        run(built, client=FakeClient(lambda c: answer(*rows[:2])), out=io.StringIO(), err=io.StringIO(), clock=clock, sleep=sleep)
    assert len(ran) == 1


def test_a_model_call_stops_the_whole_watch_at_once() -> None:
    from claude_mcp_call import ModelWasCalled

    def handler(call: Call) -> str:
        if call.tool == "list_bad":
            raise ModelWasCalled("a real model request")
        return answer({"id": 1})

    good = compile_source("good", items_source())
    bad = compile_source("bad", items_source(tool="list_bad"))
    with pytest.raises(ModelWasCalled):
        Watcher([good, bad], client=FakeClient(handler)).poll()
    built = build_watch(spec={"name": "x", **items_source(tool="list_bad")})
    code, _, err = run_it(built, FakeClient(handler))
    assert code == EXIT_FAILED and "real model call" in err


def test_an_unavailable_server_fails_only_its_source_and_is_resolved_again() -> None:
    client = FakeClient(lambda c: answer({"id": 1}), servers={"tracker": "exact:tracker"})
    good = compile_source("good", items_source())
    down = compile_source("down", items_source(server="offline"))
    logs: list[str] = []
    w = Watcher([good, down], client=client, since=0, say=logs.append)
    assert [e.source for e in w.poll()] == ["good"]
    w.poll([good, down])
    assert client.resolved.count(("offline", None)) == 2 and "down: resolve failed (2/3)" in logs[-1]
    with pytest.raises(WatchFailed) as failure:
        w.poll([good, down])
    assert failure.value.events == []  # good reported nothing new; its state still committed


def test_failures_reset_only_after_the_answer_was_processed() -> None:
    source = compile_source("items", items_source())
    w = Watcher([source], client=FakeClient(lambda c: "{not json"), max_failures=2)
    w.poll()
    with pytest.raises(WatchFailed, match="2 failed reads in a row: cannot extract"):
        w.poll([source])


def test_an_unreadable_foreach_item_does_not_cost_the_others_their_events() -> None:
    def handler(call: Call) -> str:
        if call.tool == "list_rooms":
            return json.dumps([{"room": "r1"}, {"room": "r2"}])
        return "{broken" if call.input["room"] == "r2" else answer({"id": f"{call.input['room']}:1"})

    source = compile_source("s", items_source(
        setup=[{"as": "rooms", "many": True, "server": "tracker", "tool": "list_rooms", "extract": {"format": "json"}}],
        poll={"server": "tracker", "tool": "read", "foreach": "setup.rooms", "key": "{{item.room}}", "input": {"room": "{{item.room}}"}}))
    w = Watcher([source], client=FakeClient(handler), since=0)
    assert [e.id for e in w.poll()] == ["r1:1"]
    streams = keyed(json.loads(json.dumps(w.state))["sources"], "s")["streams"]
    assert streams["item:r1"]["polled"] and "item:r2" not in streams


def test_once_reports_healthy_sources_when_another_fails_its_only_try(tmp_path: Path) -> None:
    state = tmp_path / "g.json"
    good = items_source()
    spec_group = {"sources": {"good": good, "bad": items_source(tool="list_bad")}}
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {"g": {**spec_group, "once": True, "state": str(state), "max_failures": 1, "since": 0}}})
    built = build_watch(name="g", config=config)

    def handler(call: Call) -> str | ToolFailed:
        return ToolFailed(call, "boom") if call.tool == "list_bad" else answer({"id": 7})

    code, out, err = run_it(built, FakeClient(handler))
    assert code == EXIT_OK and [e["source"] for e in json.loads(out)] == ["good"] and "saved state unchanged: bad" in err
    saved = json.loads(state.read_text())
    good_seen = keyed(saved["seen"], "good")
    assert list(good_seen) == ["7"] and not [k for k in saved.get("seen", {}) if k.split("@")[0] == "bad"]


def test_a_reply_posted_while_the_watch_starts_is_read_at_first_sight() -> None:
    clock = Clock(100.0)

    def handler(call: Call) -> str:
        if call.tool == "list_items":
            return answer({"id": "p", "ts": "40", "replies": 1})
        return json.dumps({"items": [{"rid": "old", "ts": "50"}, {"rid": "during-start", "ts": "100.5"}]})

    source = compile_source("items", fanout_spec())
    clock.now = 101  # the floor was taken at 100, the first poll runs a moment later
    w = Watcher([source], client=FakeClient(handler), clock=Clock(100.0))
    w.clock = clock
    w.floor["items"] = "100"
    assert [e.id for e in w.poll()] == ["during-start"]


def test_initial_reads_ignore_the_implicit_floor_but_since_still_applies() -> None:
    client = FakeClient(lambda c: answer({"id": "a", "ts": "10"}, {"id": "b", "ts": "500"}))
    spec = items_source(cursor="{{ts}}", floor="{{epoch}}", input={"after": "{{cursor or floor}}"})
    source = compile_source("items", spec, filters=Filters(initial=True))
    assert [e.id for e in Watcher([source], client=client, clock=Clock(100.0)).poll()] == ["a", "b"]
    assert client.calls[0][0].input == {}
    assert [e.id for e in Watcher([source], client=client, clock=Clock(100.0), since=200).poll()] == ["b"]


def test_cli_interval_wins_and_a_rate_limit_delays_only_its_source() -> None:
    built = build_watch(recipe="chrome-page-text", recipe_file=str(RECIPES / "chrome.json"), params={"tab": "1"},
                        options=Options(interval=1))
    assert built.interval == 1
    clock = Clock(0.0)

    def handler(call: Call) -> str | ToolFailed:
        return ToolFailed(call, "429 too many requests") if call.tool == "list_limited" else answer()

    fast = compile_source("fast", items_source(interval=5))
    limited = compile_source("limited", items_source(tool="list_limited"))
    w = Watcher([fast, limited], client=FakeClient(handler), clock=clock, interval=1)
    w.poll()
    assert w.next_due() == 1.0 and [s.name for s in w.due(1.0)] == ["fast"]


def test_python_watch_uses_the_text_default_id() -> None:
    client = FakeClient(lambda c: "page text")
    (batch,) = list(watch("browser", "get_page_text", extract={"format": "text"}, initial=True, once=True, client=client))
    assert [e["text"] for e in batch] == ["page text"]


def test_calendar_recipe_range_follows_days_and_start_changes_are_edits() -> None:
    write_config({"read_only": {"allow": ["outlook_calendar_search"]}})  # as the recipe file says
    sent: list[dict[str, object]] = []
    start = {"value": "2027-01-15T10:00:00"}

    def handler(call: Call) -> str:
        sent.append(dict(call.input))
        return json.dumps({"id": "e1", "subject": "Sync", "start": {"dateTime": start["value"]}, "end": {"dateTime": "x"}})

    for days in ("1", "7"):
        built = build_watch(recipe="m365-calendar", recipe_file=str(RECIPES / "m365.json"), params={"days": days})
        Watcher(built.sources, client=FakeClient(handler)).poll()
    assert sent[0]["beforeDateTime"] != sent[1]["beforeDateTime"]
    built = build_watch(recipe="m365-calendar", recipe_file=str(RECIPES / "m365.json"))
    w = Watcher(built.sources, client=FakeClient(handler))
    w.poll()
    start["value"] = "2027-01-15T11:00:00"
    (event,) = w.poll(built.sources)
    assert (event.change, event["start_time"]) == ("edited", "2027-01-15T11:00:00")


# --- Review round 2 -------------------------------------------------------------------------------------------------


def write_config(data: dict[str, object]) -> None:
    import os

    path = Path(os.environ["XDG_CONFIG_HOME"]) / "claude-mcp-call" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_python_watch_applies_the_configured_read_only_rules() -> None:
    write_config({"read_only": {"deny": ["list_items"]}, "watches": {"n": items_source()}})
    client = FakeClient(lambda c: answer())
    with pytest.raises(WatchSpecError, match=r"read_only\.deny"):
        list(watch(name="n", once=True, client=client))
    with pytest.raises(WatchSpecError, match=r"read_only\.deny"):
        list(watch("tracker", "list_items", extract={"items": "items"}, once=True, client=client))
    with pytest.raises(WatchSpecError, match=r"read_only\.deny"):
        Watcher([compile_source("x", items_source())], client=client).poll()
    assert client.calls == []
    assert list(watch("tracker", "list_items", extract={"items": "items"}, once=True, client=client,
                      policy=ReadOnlyPolicy(allow=("list_items",)))) == [[]]


def test_tools_are_checked_and_dispatched_under_their_canonical_offered_name() -> None:
    client = FakeClient(lambda c: answer(), tools=["chat_read"])
    source = compile_source("x", {"server": "tracker", "tool": "chat.read"})
    with pytest.raises(WatchSpecError, match="chat_read on full:tracker is not a known read"):
        Watcher([source], client=client, policy=ReadOnlyPolicy(deny=("full:tracker/chat_read",))).poll()
    Watcher([source], client=client, policy=ReadOnlyPolicy(allow=("chat_read",))).poll()
    assert client.calls[-1][0].tool == "chat_read"
    logs: list[str] = []
    missing = compile_source("x", {"server": "tracker", "tool": "list_gone"})
    Watcher([missing], client=client, say=logs.append).poll()
    assert "has no tool 'list_gone'" in logs[-1] and len(client.calls) == 1


def test_resource_pagination_keeps_the_checked_server_on_every_page() -> None:
    with pytest.raises(WatchSpecError, match="cannot change the server"):
        compile_source("r", {"server": "docs", "tool": "ListMcpResourcesTool", "paginate": {"param": "server", "cursor_path": "n"}})

    def handler(call: Call) -> str:
        page = int(str(call.input.get("cursor", "0")))
        return json.dumps({"items": [{"id": page}], "next": str(page + 1) if page < 2 else ""})

    client = FakeClient(handler, servers={"docs": "exact:docs"})
    source = compile_source("r", {"server": "docs", "tool": "ListMcpResourcesTool", "extract": {"items": "items"},
                                  "paginate": {"param": "cursor", "cursor_path": "next", "max_pages": 5}})
    Watcher([source], client=client, since=0).poll()
    assert [(c.input.get("server"), c.profile, exact) for c, _, exact in client.calls] == [("exact:docs", "/profiles/default", True)] * 3


def test_identity_covers_the_routing_context_and_the_since_given() -> None:
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {"n": items_source()}})
    plain = build_watch(name="n", config=config)
    work = build_watch(name="n", config=config, context={"profile": "work"})
    home = build_watch(name="n", config=config, context={"profile": "home"})
    assert plain.state_name == "n" and len({plain.identity, work.identity, home.identity}) == 3
    assert len({plain.state_name, work.state_name, home.state_name}) == 3 and work.namespace != home.namespace
    since = build_watch(name="n", config=config, overrides={"since": "2h"})
    again = build_watch(name="n", config=config, overrides={"since": "2h"})
    assert since.identity == again.identity != plain.identity and since.state_name != "n"
    from claude_mcp_call import Client
    from claude_mcp_call.watch import client_context

    pinned = Client(profile="/tmp/some-profile", autostart=False)
    try:
        assert client_context(pinned) == {"profile": str(Path("/tmp/some-profile").resolve())}
    finally:
        pinned.close()


def test_event_ids_are_namespaced_by_target_and_profile_and_stable() -> None:
    reaction = "Reactions on message:\n\n:white_check_mark: \u00d7 1 \u2014 Sam Roe (U0SAM)"

    def handler(call: Call) -> str:
        if call.tool == "slack_read_user_profile":
            return json.dumps({"result": "User ID: U0ME\n"})
        return json.dumps({"result": reaction})

    def ids(url: str, namespace: str = "") -> list[str]:
        built = build_watch(recipe="slack-reactions", recipe_file=str(RECIPES / "slack.json"), params={"url": url})
        return [e.event_id for e in Watcher(built.sources, client=FakeClient(handler), since=0, namespace=namespace).poll()]

    one = ids("https://acme.slack.com/archives/C1/p1796220616163369")
    two = ids("https://acme.slack.com/archives/C1/p1796220616163370")
    assert one != two and one == ids("https://acme.slack.com/archives/C1/p1796220616163369")
    assert one != ids("https://acme.slack.com/archives/C1/p1796220616163369", namespace="work")


def test_concurrent_once_runs_on_one_state_claim_each_event_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "c.json"
    ran: list[str] = []
    lock = threading.Lock()

    def slow_exec(*args: object, **kwargs: object) -> object:
        with lock:
            ran.append(str(kwargs.get("input")))
        time.sleep(0.3)  # the first run still holds the state while the second starts
        return subprocess.CompletedProcess(["x"], 0)

    monkeypatch.setattr(subprocess, "run", slow_exec)
    built = build_watch(spec={"name": "items", **items_source()}, options=Options(once=True, state=state, exec="x", since=0))
    codes: list[int] = []
    threads = [threading.Thread(target=lambda: codes.append(run_it(built, FakeClient(lambda c: answer({"id": 1})))[0]))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [EXIT_OK, EXIT_OK] and len(ran) == 1

    # The Python frontend takes the same lock: two once reads of one state get the event once between them.
    py_state = tmp_path / "py.json"
    got: list[int] = []

    def py_once() -> None:
        for batch in watch(spec={"name": "items", **items_source()}, once=True, since=0, state=py_state,
                           client=FakeClient(lambda c: answer({"id": 1}))):
            got.append(len(batch))
            time.sleep(0.2)

    threads = [threading.Thread(target=py_once) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == [0, 1]


def test_a_held_state_refuses_a_second_follow_or_generator(tmp_path: Path) -> None:
    from claude_mcp_call.watch import StateLock

    state = tmp_path / "held.json"
    built = build_watch(spec={"name": "items", **items_source()}, options=Options(follow=True, state=state))
    with StateLock(state):
        code, _, err = run_it(built, FakeClient(lambda c: answer()))
        assert code == EXIT_FAILED and "in use by another watch" in err
        with pytest.raises(WatchError, match="in use by another watch"):
            list(watch(spec={"name": "items", **items_source()}, state=state, timeout=1, client=FakeClient(lambda c: answer())))


def test_a_failed_once_run_never_replaces_another_watch_state(tmp_path: Path) -> None:
    state = tmp_path / "shared.json"
    first = build_watch(spec={"name": "items", **items_source()}, options=Options(once=True, state=state))
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2})])
    run_it(first, FakeClient(lambda c: next(pages)))
    code, out, _ = run_it(first, FakeClient(lambda c: next(pages)))
    assert json.loads(out)[0]["key"] == "2"
    before = state.read_bytes()
    other = build_watch(spec={"name": "items", **items_source(input={"q": "other"})}, options=Options(once=True, state=state))
    code, _, err = run_it(other, FakeClient(lambda c: ToolFailed(c, "down")))
    assert code == EXIT_FAILED and state.read_bytes() == before and "saved state is unchanged" in err
    code, out, _ = run_it(first, FakeClient(lambda c: answer({"id": 1}, {"id": 2})))
    assert (code, out) == (EXIT_OK, "[]\n")  # event 2 is not repeated


def test_python_once_keeps_deliveries_a_command_line_run_owes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = tmp_path / "o.json"
    spec = {"name": "items", **items_source()}
    pages = iter([answer({"id": 1}), answer({"id": 1}, {"id": 2})])
    cli_built = build_watch(spec=spec, options=Options(once=True, state=state, webhook="http://127.0.0.1:9/down"))
    run_it(cli_built, FakeClient(lambda c: next(pages)))
    run_it(cli_built, FakeClient(lambda c: next(pages)))
    owed = json.loads(state.read_text())["outbox"]
    assert len(owed["webhook"]["events"]) == 1
    (batch,) = list(watch(spec=spec, once=True, state=state, client=FakeClient(lambda c: answer({"id": 1}, {"id": 2}, {"id": 3}))))
    assert [e.id for e in batch] == ["3"] and json.loads(state.read_text())["outbox"] == owed


def test_fanout_reads_stay_owed_until_they_succeed_and_failures_count() -> None:
    clock = Clock(100.0)
    replies = {"mode": "fail"}

    def handler(call: Call) -> str | ToolFailed:
        if call.tool == "list_items":  # an incremental parent query: a parent is listed once
            return answer({"id": "p", "ts": "101", "replies": 1}) if not call.input.get("after") else answer()
        if replies["mode"] == "fail":
            return ToolFailed(call, "boom")
        if replies["mode"] == "limit":
            return ToolFailed(call, "HTTP 429 Too Many Requests")
        return json.dumps({"items": [{"rid": "r1", "ts": "102"}]})

    spec = fanout_spec()
    spec["input"] = {"after": "{{cursor}}"}
    source = compile_source("items", spec)
    client = FakeClient(handler)
    logs: list[str] = []
    w = Watcher([source], client=client, clock=clock, say=logs.append)
    w.floor["items"] = "100"
    assert [e.id for e in w.poll()] == ["p"] and "partial read failed (1/3): boom" in logs[-1]
    assert w.poll([source]) == [] and "partial read failed (2/3): boom" in logs[-1]
    replies["mode"] = "limit"
    assert w.poll([source]) == [] and w.next_due() >= clock.now + 60
    replies["mode"] = "ok"
    (event,) = w.poll([source])
    assert event.id == "r1" and client.tools_called().count("read_replies") == 4
    assert w.poll([source]) == [] and client.tools_called().count("read_replies") == 4  # nothing owed any more

    replies["mode"] = "fail"
    again = compile_source("items", spec)
    strict = Watcher([again], client=FakeClient(handler), clock=clock, max_failures=2)
    strict.floor["items"] = "100"
    strict.poll()
    with pytest.raises(WatchFailed, match="2 failed reads in a row: boom"):
        strict.poll([again])


def test_an_explicit_mode_replaces_a_named_watch_mode() -> None:
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {"f": {**items_source(), "follow": True}, "o": {**items_source(), "once": True}}})
    once = build_watch(name="f", config=config, overrides={"once": True})
    assert once.options.once and not once.options.follow
    follow = build_watch(name="o", config=config, overrides={"follow": True})
    assert follow.options.follow and not follow.options.once
    both = build_watch(name="f", config=config, overrides={"once": True, "follow": True})
    with pytest.raises(WatchSpecError, match="cannot be used together"):
        run(both, client=FakeClient(lambda c: answer()), out=io.StringIO(), err=io.StringIO())


def test_jira_recipes_use_the_selected_site_for_queries_and_links() -> None:
    sites = json.dumps([{"id": "c-1", "url": "https://one.example.net"}, {"id": "c-2", "url": "https://two.example.net"}])
    sent: list[Call] = []

    def handler(call: Call) -> str:
        sent.append(call)
        if call.tool == "getAccessibleAtlassianResources":
            return sites
        if call.tool == "getJiraIssue":
            return json.dumps({"fields": {"comment": {"comments": [{"id": "9", "body": "hi", "author": {"displayName": "A"}}]}}})
        return json.dumps({"data": {"issues": [{"key": "K-1", "fields": {"summary": "s", "status": {"name": "Open"}, "updated": "u"}}]}})

    for recipe in ("jira-issues", "jira-comments"):
        sent.clear()
        built = build_watch(recipe=recipe, recipe_file=str(RECIPES / "jira.json"), params={"cloud_id": "c-2"},
                            filters=Filters(initial=True))
        events = Watcher(built.sources, client=FakeClient(handler)).poll()
        assert events and all(str(e["permalink"]).startswith("https://two.example.net/browse/K-1") for e in events), recipe
        assert all(e["issue_key"] == "K-1" and e["key"] == "K-1:9" for e in events if e["kind"] == "jira-comment")
        assert {c.input.get("cloudId") for c in sent if c.tool != "getAccessibleAtlassianResources"} == {"c-2"}
    built = build_watch(recipe="jira-issues", recipe_file=str(RECIPES / "jira.json"), params={"cloud_id": "c-9"})
    logs: list[str] = []
    Watcher(built.sources, client=FakeClient(handler), say=logs.append).poll()
    assert "no accessible Atlassian site has cloud_id c-9" in logs[-1]


# --- Review round 3 -------------------------------------------------------------------------------------------------


def test_an_owed_fanout_read_survives_a_missing_child_tool() -> None:
    clock = Clock(100.0)

    def handler(call: Call) -> str:
        if call.tool == "list_items":  # incremental: the parent is listed once
            return answer({"id": "p", "ts": "101", "replies": 1}) if not call.input.get("after") else answer()
        return json.dumps({"items": [{"rid": "r1", "ts": "102"}]})

    spec = fanout_spec()
    spec["input"] = {"after": "{{cursor}}"}
    source = compile_source("items", spec)
    client = FakeClient(handler, tools=["list_items"])  # read_replies is missing for one poll
    logs: list[str] = []
    w = Watcher([source], client=client, clock=clock, say=logs.append)
    w.floor["items"] = "100"
    assert [e.id for e in w.poll()] == ["p"] and "partial read failed (1/3)" in logs[-1] and "read_replies" in logs[-1]
    parents = keyed(json.loads(json.dumps(w.state))["sources"], "items")["parents"]
    assert parents["p"]["pending"]["trigger"] == "1"
    client.offered.append(FakeSpec("read_replies"))
    (event,) = w.poll([source])
    assert event.id == "r1" and w._runtime["items"].failures == 0


def test_a_failed_foreach_item_counts_and_a_rate_limit_backs_off_while_siblings_report() -> None:
    clock = Clock(0.0)
    mode = {"r2": "limit"}

    def handler(call: Call) -> str | ToolFailed:
        if call.tool == "list_rooms":
            return json.dumps([{"room": "r1"}, {"room": "r2"}])
        room = str(call.input["room"])
        if room == "r2" and mode["r2"] == "limit":
            return ToolFailed(call, "HTTP 429 Too Many Requests")
        if room == "r2" and mode["r2"] == "broken":
            return "{broken"
        return answer({"id": f"{room}:{clock.now}"})

    source = compile_source("s", items_source(
        setup=[{"as": "rooms", "many": True, "server": "tracker", "tool": "list_rooms", "extract": {"format": "json"}}],
        poll={"server": "tracker", "tool": "read", "foreach": "setup.rooms", "key": "{{item.room}}", "input": {"room": "{{item.room}}"}}))
    logs: list[str] = []
    w = Watcher([source], client=FakeClient(handler), clock=clock, since=0, say=logs.append, max_failures=2)
    assert [e.id for e in w.poll()] == ["r1:0.0"]  # the healthy room reports
    assert w.backoff == 60.0 and w.next_due() == 60.0 and "rate limited (1/10)" in logs[-1]
    clock.now = 60
    mode["r2"] = "broken"
    assert [e.id for e in w.poll([source])] == ["r1:60"]
    assert "partial read failed (1/2): cannot extract" in logs[-1]
    clock.now = 120
    with pytest.raises(WatchFailed, match="2 failed reads in a row") as failure:
        w.poll([source])
    assert [e.id for e in failure.value.events] == ["r1:120"]  # still delivered
    mode["r2"] = "ok"
    w2 = Watcher([source], client=FakeClient(handler), clock=clock, since=0, max_failures=2)
    w2.poll()
    assert w2._runtime["s"].failures == 0 and w2._runtime["s"].rate_limits == 0


class RoutedClient(FakeClient):
    """Resolves keys as one Claude Code profile would: its own exact server names and profile folder."""

    def __init__(self, handler: Callable[[Call], str | ToolFailed], exact: str, folder: str):
        super().__init__(handler)
        self.exact, self.folder = exact, folder

    def resolve(self, key: str, *, profile: str | None = None) -> FakeEntry:
        self.resolved.append((key, profile))
        return FakeEntry(self.exact, FakeProfile(self.folder), self.offered)


def test_state_and_event_ids_are_bound_to_the_resolved_route() -> None:
    source = compile_source("items", items_source())
    home = RoutedClient(lambda c: answer({"id": 1}), "plugin:tracker:tracker", "/profiles/home")
    work = RoutedClient(lambda c: answer({"id": 1}), "plugin:tracker:tracker", "/profiles/work")
    first = Watcher([source], client=home, since=0)
    (a,) = first.poll()
    second = Watcher([source], client=work, since=0)
    second.load_state(first.snapshot())  # the same state file, but default_profile now routes to another folder
    (b,) = second.poll()  # not suppressed by the other route's seen ids
    assert a.id == b.id == "1" and a.event_id != b.event_id
    keys = list(json.loads(json.dumps(second.state))["sources"])
    assert len(keys) == 2 and all(k.startswith("items@") for k in keys)
    third = Watcher([source], client=RoutedClient(lambda c: answer({"id": 1}), "plugin:tracker:tracker", "/profiles/home"),
                    since=0)
    third.load_state(second.snapshot())
    assert third.poll() == []  # back on the first route: its own state still applies
    other_server = RoutedClient(lambda c: answer({"id": 1}), "tracker", "/profiles/home")
    fourth = Watcher([source], client=other_server, since=0)
    fourth.load_state(third.snapshot())
    assert [e.id for e in fourth.poll()] == ["1"]  # another exact server in the same folder is another route


def test_python_once_raises_on_an_outage_but_not_on_a_quiet_or_partial_poll() -> None:
    down = FakeClient(lambda c: ToolFailed(c, "server down"))
    with pytest.raises(WatchError, match="every source failed"):
        list(watch("tracker", "list_items", extract={"items": "items"}, once=True, client=down))
    assert list(watch("tracker", "list_items", extract={"items": "items"}, once=True, client=FakeClient(lambda c: answer()))) == [[]]
    from claude_mcp_call.config import parse_config

    config = parse_config({"watches": {"g": {"sources": {"ok": items_source(), "bad": items_source(tool="list_bad")}}}})

    def handler(call: Call) -> str | ToolFailed:
        return ToolFailed(call, "down") if call.tool == "list_bad" else answer({"id": 3})

    (batch,) = list(watch(name="g", once=True, since=0, config=config, client=FakeClient(handler)))
    assert [e.source for e in batch] == ["ok"]


def test_comment_events_keep_the_record_key_and_name_the_issue() -> None:
    sites = json.dumps([{"id": "c-1", "url": "https://one.example.net"}])

    def handler(call: Call) -> str:
        if call.tool == "getAccessibleAtlassianResources":
            return sites
        if call.tool == "getJiraIssue":
            return json.dumps({"fields": {"comment": {"comments": [{"id": "9", "body": "hi", "author": {"displayName": "A"}},
                                                                  {"id": "10", "body": "yo", "author": {"displayName": "B"}}]}}})
        return json.dumps({"data": {"issues": [{"key": "K-1", "fields": {"summary": "s", "updated": "u"}}]}})

    built = build_watch(recipe="jira-comments", recipe_file=str(RECIPES / "jira.json"), filters=Filters(initial=True))
    comments = [e for e in Watcher(built.sources, client=FakeClient(handler)).poll() if e["kind"] == "jira-comment"]
    assert [(e["issue_key"], e["key"]) for e in comments] == [("K-1", "K-1:9"), ("K-1", "K-1:10")]
    with pytest.raises(WatchSpecError, match="emit cannot set key"):
        compile_source("x", {**items_source(), "emit": {"key": "{{id}}"}})
    with pytest.raises(WatchSpecError, match=r"fanout\.emit cannot set source"):
        compile_source("x", fanout_spec(emit={"source": "x"}))


def test_a_source_folder_install_reports_its_version(tmp_path: Path) -> None:
    """Homebrew installs the package as a folder with a VERSION file and no distribution metadata."""
    import shutil
    import sys

    shutil.copytree(ROOT / "src" / "claude_mcp_call", tmp_path / "claude_mcp_call")
    (tmp_path / "claude_mcp_call" / "VERSION").write_text("9.8.7\n")
    done = subprocess.run([sys.executable, "-S", "-P", "-m", "claude_mcp_call", "--version"], cwd=tmp_path,
                          env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True,
                          check=False)
    assert done.stdout.strip() == "claude-mcp-call 9.8.7", done.stderr
