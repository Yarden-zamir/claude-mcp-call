import json
import re

import pytest

from claude_mcp_call.extract import (
    ExtractError,
    Scope,
    contains_any,
    evaluate,
    extract,
    fingerprint,
    lookup,
    matches,
    parse_where,
    regex_any,
    render,
    render_text,
)

NOON = 1_800_000_000.0  # 2027-01-15T08:00:00Z


def scope(record: dict | None = None, **roots: object) -> Scope:
    return Scope(record or {}, roots, cursor="17.5", floor="10", clock=lambda: NOON)


def test_lookup_paths() -> None:
    data = {"data": {"issues": [{"key": "A-1", "fields": {"status": {"name": "Open"}}}]}}
    assert lookup(data, "data.issues.0.fields.status.name") == "Open"
    assert lookup(data, "data.missing.x") is None
    assert lookup(data, "data.issues.9") is None
    assert lookup(data, "") is data


def test_render_keeps_types_and_joins_text() -> None:
    s = scope({"n": 3, "tags": ["a", "b"], "ok": False}, params={"ts_a": "1796", "ts_b": "220616", "empty": ""})
    assert render("{{n}}", s) == 3
    assert render("{{tags}}", s) == ["a", "b"]
    assert render("n={{n}} ok={{ok}} tags={{tags}}", s) == 'n=3 ok=false tags=["a", "b"]'
    assert render("{{params.empty or (params.ts_a + '.' + params.ts_b)}}", s) == "1796.220616"
    assert render({"a": ["{{n}}", "x{{n}}"]}, s) == {"a": [3, "x3"]}
    assert render("{{missing}}", s) is None
    assert render_text("[{{missing}}]", s) == "[]"


def test_filters_and_builtins() -> None:
    s = scope({"ts": "1796.220616", "name": "Ab C", "items": ["x", "y"]}, params={"days": 2})
    assert evaluate("ts | nodot", s) == "1796220616"
    assert evaluate("name | lower", s) == "ab c"
    assert evaluate("items | join:'+'", s) == "x+y"
    assert evaluate("'a b' | split:' '", s) == ["a", "b"]
    assert evaluate("missing | default:'none'", s) == "none"
    assert evaluate("name | replace:'Ab':'Xy' | upper", s) == "XY C"
    assert evaluate("'abcdef' | truncate:4", s) == "abc…"
    assert evaluate("items | first", s) == "x" and evaluate("items | last", s) == "y" and evaluate("items | len", s) == 2
    assert evaluate("'3.7' | int", s) == 3
    assert evaluate("'a/b c' | urlencode", s) == "a%2Fb%20c"
    assert evaluate("record | json", s) == json.dumps({"ts": "1796.220616", "name": "Ab C", "items": ["x", "y"]})
    assert evaluate("epoch", s) == "1800000000"
    assert evaluate("now", s) == "2027-01-15T08:00:00Z"
    assert evaluate("epoch_ago:60", s) == "1799999940"
    assert evaluate("iso_ago:3600", s) == "2027-01-15T07:00:00Z"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(evaluate("days_ago:params.days", s)))
    assert evaluate("cursor", s) == "17.5" and evaluate("floor", s) == "10"


@pytest.mark.parametrize("bad", ["a +", "(a", "a | nope", "days_ago:x", "'x' 'y'", "a $$ b"])
def test_bad_templates_raise(bad: str) -> None:
    with pytest.raises(ExtractError):
        evaluate(bad, scope())


def test_roots_shadow_record_fields_but_record_root_reaches_them() -> None:
    s = scope({"parent": "own"}, parent={"ts": "1"})
    assert evaluate("parent.ts", s) == "1"
    assert evaluate("record.parent", s) == "own"


def test_json_items_fields_and_fallback_paths() -> None:
    text = json.dumps({"data": {"issues": [{"key": "A-1", "fields": {"status": {"name": "Open"}}}, {"key": "A-2", "fields": {}}]}})
    records = extract(text, {"format": "json", "items": "data.issues", "fields": {"status": "fields.status.name"}})
    assert [(r["key"], r["status"]) for r in records] == [("A-1", "Open"), ("A-2", None)]
    assert extract(json.dumps([{"id": 1}]), {"items": ["data.x", ""]}) == [{"id": 1}]
    assert extract(json.dumps({"id": 1}), {}) == [{"id": 1}]
    assert extract(json.dumps([1, 2]), {"format": "json"}) == [{"value": 1}, {"value": 2}]


def test_ndjson_accepts_concatenated_objects() -> None:
    text = '{"id":"a","isRead":false}{"id":"b","isRead":true}\n{"id":"c"}'
    assert [r["id"] for r in extract(text, {"format": "ndjson"})] == ["a", "b", "c"]
    assert [r["id"] for r in extract(text, {})] == ["a", "b", "c"]  # auto
    with pytest.raises(ExtractError, match="not NDJSON"):
        extract("{nope", {"format": "ndjson"})


CHANNEL = ("Channel: DM (D03AY13CPF0)\n\n=== Message from Pat Doe <pat@example.com> (U1) at 2026-12-19 04:42:58 IST === \n"
           "Message TS: 1797648178.143759\n> hello there\n> second line\n> Thread: 2 replies (latest: 2026-12-19 04:43:02 IST)\n"
           "> Reactions: eyes (1)\n\n=== Message from Bot (B2) at 2026-12-19 04:40:00 IST === \nMessage TS: 1797648000.000001\n> beep")
CHANNEL_SPEC = {
    "format": "blocks", "unwrap": ["messages"], "split": r"\n(?==== Message from )",
    "context": {"channel_id": r"^Channel:.*?\((?:ID:\s*)?([CDG][A-Z0-9]+)\)"},
    "fields": {"ts": r"^Message TS:\s*([\d.]+)", "author_id": r"\(([UB]\w+)\) at ",
               "text": {"regex": r"^Message TS:[^\n]*\n((?:>.*(?:\n|$))*)",
                        "sub": [[r"^> (?:Thread|Reactions): .*$\n?", ""], [r"^> ?", ""]]},
               "replies": {"regex": r"^> Thread: (\d+) repl", "type": "int", "default": 0}},
}


def test_blocks_split_fields_context_and_unwrap() -> None:
    records = extract(json.dumps({"messages": CHANNEL}), CHANNEL_SPEC)
    assert records[0] == {"channel_id": "D03AY13CPF0", "replies": 0}  # the header block: no ts, a watch drops it by id
    first, second = records[1:]
    assert first == {"channel_id": "D03AY13CPF0", "ts": "1797648178.143759", "author_id": "U1",
                     "text": "hello there\nsecond line", "replies": 2}
    assert second["author_id"] == "B2" and second["replies"] == 0 and second["text"] == "beep"


def test_blocks_pattern_and_each_explode_repeating_items() -> None:
    text = "Reactions on message:\n\n:eyes: \u00d7 2 — Pat (U1), Sam (U2)\n:white_check_mark: \u00d7 1 — Pat (U1)"
    spec = {"format": "blocks", "split": r"\n", "pattern": r"^:(?P<emoji>[^:\s]+):\s*\S+\s*\d+\s*\S+\s*(?P<users>.+)$",
            "each": {"from": "users", "pattern": r"(?P<user>[^,()]+?)\s*\((?P<user_id>U\w+)\)"}}
    got = [(r["emoji"], r["user"], r["user_id"]) for r in extract(text, spec)]
    assert got == [("eyes", "Pat", "U1"), ("eyes", "Sam", "U2"), ("white_check_mark", "Pat", "U1")]


def test_text_format_and_structural_where() -> None:
    assert extract("whole page", {"format": "text"}) == [{"text": "whole page"}]
    records = extract('[{"id": 1, "kind": "a"}, {"id": 2, "kind": "b"}]', {"where": "kind = b"})
    assert records == [{"id": 2, "kind": "b"}]


@pytest.mark.parametrize("spec", [{"format": "xml"}, {"bogus": 1}, {"format": "blocks", "split": "("},
                                  {"format": "blocks", "fields": {"x": {"regex": "a", "sub": "nope"}}}, {"flags": "q"}])
def test_bad_specs_raise(spec: dict) -> None:
    with pytest.raises(ExtractError):
        extract("abc", spec)


def test_where_operators() -> None:
    record = {"n": "10", "name": "Deploy done", "isRead": False, "tags": ["a", "b"], "empty": ""}
    s = scope(record, setup={"me": {"uid": "U1"}})

    def ok(text: str) -> bool:
        return matches(record, [parse_where(text)], s)

    assert ok("n = 10") and ok("n == 10.0") and ok("n != 9") and ok("n > 9") and ok("n >= 10") and not ok("n < 10")
    assert ok("isRead = false") and ok("!isRead") and not ok("isRead") and ok("!empty") and ok("name")
    assert ok("name ~ (?i)deploy") and ok("name !~ failed") and ok("tags in b,c") and ok("n not in 1,2")
    assert ok("name != {{setup.me.uid}}") and ok("missing != x") and not ok("missing > 1")
    assert ok("name = 'Deploy done'") and ok("{{n}} = 10")
    with pytest.raises(ExtractError):
        parse_where("   ")
    with pytest.raises(ExtractError):
        parse_where("a b c")


def test_contains_and_regex_use_text_or_whole_record() -> None:
    assert contains_any({"text": "The Deploy is done"}, ["deploy"])
    assert not contains_any({"text": "nothing", "other": "deploy"}, ["deploy"])
    assert contains_any({"subject": "deploy"}, ["DEPLOY"])  # no text field: the whole record
    assert contains_any({}, [])
    assert regex_any({"text": "build #42 failed"}, [re.compile(r"#\d+ failed")])
    assert fingerprint({"a": 1}) == fingerprint({"a": 1}) != fingerprint({"a": 2})
