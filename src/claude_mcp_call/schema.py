"""JSON Schema helpers for tool inputs: CLI value coercion, human type names and Python type expressions.

Only the parts of JSON Schema that tool inputs use: `type` (a name or a list), `enum`, `const`, `items`,
`anyOf` / `oneOf`, `properties`, `required`, `default` and `description`. `$ref` and other keywords fall back to
"any value".
"""

import json
import keyword
from collections.abc import Mapping, Sequence

__all__ = ["coerce", "describe_type", "properties", "py_type", "required", "types_of"]

type Schema = Mapping[str, object]

_ORDER = ("boolean", "integer", "number", "array", "object", "string", "null")
_TRUE = frozenset({"true", "yes", "on", "1"})
_FALSE = frozenset({"false", "no", "off", "0"})


def _members(schema: Schema) -> list[Schema]:
    out: list[Schema] = []
    for key in ("anyOf", "oneOf"):
        value = schema.get(key)
        if isinstance(value, list):
            out.extend(m for m in value if isinstance(m, Mapping))
    return out


def types_of(schema: Schema) -> list[str]:
    """The JSON types a schema admits, most specific first; [] means any value."""
    found: set[str] = set()
    raw = schema.get("type")
    if isinstance(raw, str):
        found.add(raw)
    elif isinstance(raw, list):
        found.update(t for t in raw if isinstance(t, str))
    for member in _members(schema):
        found.update(types_of(member))
    enum = schema.get("enum")
    values: list[object] = list(enum) if isinstance(enum, list) else []
    if "const" in schema:
        values.append(schema["const"])
    found.update(_json_type(v) for v in values)
    return [t for t in _ORDER if t in found]


def _json_type(value: object) -> str:
    match value:
        case None:
            return "null"
        case bool():
            return "boolean"
        case int():
            return "integer"
        case float():
            return "number"
        case list():
            return "array"
        case dict():
            return "object"
    return "string"


def _items(schema: Schema) -> Schema:
    items = schema.get("items")
    if isinstance(items, Mapping):
        return items
    for member in _members(schema):
        if "array" in types_of(member):
            return _items(member)
    return {}


def _enum(schema: Schema) -> list[object] | None:
    values: list[object] = []
    found = False
    for candidate in [schema, *_members(schema)]:
        enum = candidate.get("enum")
        if isinstance(enum, list):
            values.extend(enum)
            found = True
        if "const" in candidate:
            values.append(candidate["const"])
            found = True
    return values if found else None


def coerce(text: str, schema: Schema) -> object:
    """A `key=value` string as the value the schema wants. Strings stay strings; numbers, booleans, null, arrays
    and objects are parsed. An array takes a JSON array or one item. Raises ValueError with what was expected."""
    kinds = types_of(schema)
    enum = _enum(schema)
    if enum is not None:
        for value in enum:
            if value == text or (not isinstance(value, str) and json.dumps(value) == text):
                return value
    closed = schema.get("enum")
    if isinstance(closed, list):  # a closed list: anything else would be rejected by the server
        raise ValueError("expected one of " + ", ".join(json.dumps(v) for v in closed) + f", got {text!r}")
    if not kinds or "string" in kinds:
        return text
    if "boolean" in kinds and text.lower() in _TRUE | _FALSE:
        return text.lower() in _TRUE
    if "null" in kinds and text == "null":
        return None
    if "integer" in kinds or "number" in kinds:
        try:
            number = json.loads(text)
        except ValueError:
            number = None
        if isinstance(number, int) and not isinstance(number, bool):
            return number
        if isinstance(number, float) and "number" in kinds:
            return number
        if isinstance(number, float) and number.is_integer():
            return int(number)
    if "array" in kinds:
        if text.lstrip().startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"expected a JSON array: {exc}") from None
            if isinstance(parsed, list):
                return parsed
        return [coerce(text, _items(schema))]
    if "object" in kinds:
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"expected a JSON object: {exc}") from None
        if isinstance(parsed, dict):
            return parsed
    expected = " or ".join(kinds)
    if enum is not None:
        expected = "one of " + ", ".join(json.dumps(v) for v in enum)
    raise ValueError(f"expected {expected}, got {text!r}")


def properties(schema: Schema) -> dict[str, Schema]:
    raw = schema.get("properties")
    if not isinstance(raw, Mapping):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, Mapping)}


def required(schema: Schema) -> list[str]:
    raw = schema.get("required")
    return [str(r) for r in raw] if isinstance(raw, list) else []


def _union(parts: list[str], any_name: str) -> str:
    pieces = [piece for part in parts for piece in part.split(" | ")]
    return any_name if any_name in pieces else " | ".join(dict.fromkeys(pieces))


def _split(schema: Schema) -> tuple[Schema, list[Schema]]:
    """(the schema without anyOf/oneOf, its union members)."""
    return {k: v for k, v in schema.items() if k not in ("anyOf", "oneOf")}, _members(schema)


def describe_type(schema: Schema) -> str:
    """`string`, `integer`, `array of string`, `"a" | "b"`, `string | null`, or `any`. Union members render one by
    one (`"asc" | "desc" | null`)."""
    own, members = _split(schema)
    if members:
        parts = [describe_type(m) for m in members]
        if own.get("type") or "enum" in own or "const" in own:
            parts.insert(0, describe_type(own))
        return _union(parts, "any")
    enum = _enum(schema)
    if enum is not None:
        return " | ".join(json.dumps(v) for v in enum)
    kinds = types_of(schema)
    if not kinds:
        return "any"
    names = []
    for kind in kinds:
        if kind == "array":
            inner = _items(schema)
            names.append(f"array of {describe_type(inner)}" if inner else "array")
        else:
            names.append(kind)
    return " | ".join(names)


_PY = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}


def py_type(schema: Schema, depth: int = 0) -> str:
    """A Python type expression for a schema (uses `Literal`, `Any`, `list`, `dict`). Union members render one by
    one (`Literal['asc', 'desc'] | None`)."""
    own, members = _split(schema)
    if members and depth <= 4:
        parts = [py_type(m, depth + 1) for m in members]
        if own.get("type") or "enum" in own or "const" in own:
            parts.insert(0, py_type(own, depth + 1))
        return _union(parts, "Any")
    enum = _enum(schema)
    if enum is not None and enum and all(isinstance(v, str | int | bool) or v is None for v in enum):
        literals = [repr(v) for v in enum if v is not None]
        parts = [f"Literal[{', '.join(literals)}]"] if literals else []
        if any(v is None for v in enum):
            parts.append("None")
        return " | ".join(parts)
    kinds = types_of(schema)
    if not kinds or depth > 4:
        return "Any"
    parts = []
    for kind in kinds:
        if kind == "array":
            inner = _items(schema)
            parts.append(f"list[{py_type(inner, depth + 1) if inner else 'Any'}]")
        elif kind == "object":
            parts.append("dict[str, Any]")
        else:
            parts.append(_PY[kind])
    if "integer" in kinds and "number" in kinds:
        parts.remove("int")
    return " | ".join(dict.fromkeys(parts))


def is_identifier(name: str) -> bool:
    return name.isidentifier() and not keyword.iskeyword(name)


def param_order(schema: Schema) -> tuple[Sequence[str], Sequence[str]]:
    """(required, optional) property names, in schema order."""
    props = properties(schema)
    req = [n for n in required(schema) if n in props] + [n for n in required(schema) if n not in props]
    opt = [n for n in props if n not in req]
    return req, opt
