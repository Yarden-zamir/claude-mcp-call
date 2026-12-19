import io
import json
from pathlib import Path

import pytest

from claude_mcp_call.cli import UsageError, parse_tool_args
from claude_mcp_call.schema import coerce, describe_type, py_type, types_of

PROPS: dict[str, dict[str, object]] = {
    "text": {"type": "string", "description": "the text"},
    "limit": {"type": "integer"},
    "ratio": {"type": "number"},
    "flag": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "ids": {"type": "array", "items": {"type": "integer"}},
    "opts": {"type": "object"},
    "mode": {"type": "string", "enum": ["fast", "slow"]},
    "level": {"enum": [1, 2, 3]},
    "maybe": {"type": ["integer", "null"]},
    "either": {"anyOf": [{"type": "integer"}, {"type": "boolean"}]},
    "free": {},
}
SCHEMA: dict[str, object] = {"type": "object", "properties": PROPS, "required": ["text"]}
STRICT: dict[str, object] = {**SCHEMA, "additionalProperties": False}


def parse(*tokens: str, schema: dict[str, object] = SCHEMA, stdin: str = "") -> dict[str, object]:
    return parse_tool_args(tokens, schema, io.StringIO(stdin))


def test_key_value_coerced_by_schema() -> None:
    got = parse("text=10", "limit=10", "ratio=0.5", "flag=true", "tags=a", "ids=7", "mode=fast", "level=2", "maybe=null",
                "either=yes", "free=raw")
    assert got == {"text": "10", "limit": 10, "ratio": 0.5, "flag": True, "tags": ["a"], "ids": [7], "mode": "fast",
                   "level": 2, "maybe": None, "either": True, "free": "raw"}
    assert parse("ratio=3")["ratio"] == 3 and parse("limit=3.0")["limit"] == 3
    assert parse("flag=no", "flag2=no") == {"flag": False, "flag2": "no"}  # unknown keys stay strings
    assert parse("tags=[\"a\", \"b\"]", "ids=[1,2]", "opts={\"k\": 1}") == {"tags": ["a", "b"], "ids": [1, 2], "opts": {"k": 1}}
    assert parse("text=a=b") == {"text": "a=b"}  # only the first `=` splits
    assert parse("text=") == {"text": ""}
    assert parse("text=hello world") == {"text": "hello world"}


def test_repeated_array_keys_append() -> None:
    assert parse("tags=a", "tags=b", "ids=1", "ids=[2,3]") == {"tags": ["a", "b"], "ids": [1, 2, 3]}
    with pytest.raises(UsageError, match="text given twice"):
        parse("text=a", "text=b")


def test_raw_json_values() -> None:
    assert parse("flag:=true", "limit:=5", "tags:=[\"x\"]", "text:=\"s\"", "opts:={\"a\": [1]}", "free:=null") == {
        "flag": True, "limit": 5, "tags": ["x"], "text": "s", "opts": {"a": [1]}, "free": None}
    assert parse("limit:=\"10\"") == {"limit": "10"}  # := is never coerced
    with pytest.raises(UsageError, match="flag:= needs JSON"):
        parse("flag:=yes please")


def test_files_and_stdin(tmp_path: Path) -> None:
    body = tmp_path / "body.txt"
    body.write_text("line 1\nline 2\n")
    data = tmp_path / "data.json"
    data.write_text('{"x": [1, 2]}')
    tags = tmp_path / "tags.json"
    tags.write_text('["p", "q"]')
    assert parse(f"text=@{body}", f"opts:=@{data}", f"tags=@{tags}") == {
        "text": "line 1\nline 2\n", "opts": {"x": [1, 2]}, "tags": ["p", "q"]}
    assert parse("text=@-", stdin="from stdin") == {"text": "from stdin"}
    assert parse("text=\\@here") == {"text": "@here"}
    with pytest.raises(UsageError, match=r"no such file: here \(to pass a literal '@', write \\@here\)"):
        parse("text=@here")


def test_json_objects() -> None:
    assert parse('{"text": "a", "limit": 1}', "limit=2") == {"text": "a", "limit": 2}
    assert parse("-", "flag=true", stdin='{"text": "piped"}') == {"text": "piped", "flag": True}
    assert parse("--", "text=x") == {"text": "x"}
    with pytest.raises(UsageError, match="must be a JSON object"):
        parse("-", stdin="[1]")
    with pytest.raises(UsageError, match="not valid JSON"):
        parse("{nope")


def test_errors_name_the_problem() -> None:
    with pytest.raises(UsageError, match=r"limit: expected integer, got 'ten'"):
        parse("limit=ten")
    with pytest.raises(UsageError, match=r"flag: expected boolean"):
        parse("flag=maybe")
    with pytest.raises(UsageError, match=r"mode: expected one of \"fast\", \"slow\""):
        parse("mode=medium")
    with pytest.raises(UsageError, match=r"opts: expected a JSON object"):
        parse("opts=x")
    with pytest.raises(UsageError, match=r"expected key=value"):
        parse("positional")
    with pytest.raises(UsageError, match=r"unknown parameter 'nope' \(parameters: text, limit"):
        parse("nope=1", schema=STRICT)
    assert parse("nope=1") == {"nope": "1"}  # open schemas take any key


def test_schema_helpers() -> None:
    assert types_of({"type": ["null", "string"]}) == ["string", "null"]
    assert types_of({"enum": ["a", 1]}) == ["integer", "string"]
    assert types_of({}) == []
    assert coerce("5", {"anyOf": [{"type": "string"}, {"type": "integer"}]}) == "5"  # strings stay strings
    assert describe_type(PROPS["tags"]) == "array of string"
    assert describe_type(PROPS["mode"]) == '"fast" | "slow"'
    assert describe_type(PROPS["maybe"]) == "integer | null"
    assert describe_type({}) == "any"
    assert py_type(PROPS["tags"]) == "list[str]"
    assert py_type(PROPS["mode"]) == "Literal['fast', 'slow']"
    assert py_type(PROPS["maybe"]) == "int | None"
    assert py_type({"type": ["integer", "number"]}) == "float"
    assert py_type({"type": "object"}) == "dict[str, Any]"
    assert py_type({"enum": ["a", None]}) == "Literal['a'] | None"
    assert py_type({}) == "Any"
    either = {"anyOf": [{"type": "string", "enum": ["asc", "desc"]}, {"type": "null"}]}
    assert py_type(either) == "Literal['asc', 'desc'] | None"
    assert describe_type(either) == '"asc" | "desc" | null'
    assert py_type({"anyOf": [{"type": "integer"}, {}]}) == "Any"
    assert py_type({"oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]}) == "list[str] | str"
    json.dumps(SCHEMA)  # the fixture stays JSON
