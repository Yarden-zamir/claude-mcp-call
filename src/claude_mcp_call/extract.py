"""Generic record extraction, safe templates and filters for `cmcp watch`.

Nothing here knows any server. A watch turns a tool's answer into records with an `extract` spec, names each record
with templates (`id`, `cursor`, `fingerprint`) and keeps or drops it with filters.

Extract formats:

- `json`: the answer is JSON. `items` is a dotted path to the array of records (`data.issues`); without it a list is
  the records and an object is one record. `fields` adds fields from dotted paths (`"status": "fields.status.name"`).
- `ndjson`: one JSON value after another (newline-separated or simply concatenated); each object is a record.
- `blocks`: plain text or Markdown. `split` (a regex) cuts it into blocks; `pattern` (a regex with named groups) and
  `fields` (`name: regex`, first group) read each block. `each` repeats a regex over a block and makes one record per
  match (one record per user of a reaction line, one per line of a list). `context` reads fields once from the
  whole text and adds them to every record.
- `text`: the whole answer is one record `{"text": ...}`; a change of the text is a change of the record.

`unwrap` names dotted paths of a JSON wrapper whose string value is the real text (`{"messages": "..."}`). `where`
in an extract spec drops records structurally (they are never seen).

Templates (`{{...}}`) are a tiny expression language, never `eval`: names (`ts`, `fields.status.name`,
`params.url`, `setup.me.uid`, `item.channel_id`, `parent.ts`), strings (`'.'`), numbers, `a + b` (joins text, or
lists), `a or b` (the first non-empty value), parentheses, and filters after `|`: `lower`, `upper`, `strip`, `nodot`,
`int`, `float`, `str`, `json`, `len`, `first`, `last`, `join:SEP`, `split:SEP`, `default:VALUE`, `replace:OLD:NEW`,
`truncate:N`, `urlencode`. Built-ins: `now` (ISO UTC), `epoch`, `today`, `days_ago:N`, `epoch_ago:SECONDS`,
`days_ahead:N`, `iso_ago:SECONDS`, `cursor` and `floor`. A string that is exactly one `{{expr}}` keeps the value's type (a list stays a
list); otherwise values are joined into the text.

Filters: `field = value`, `!=`, `>`, `>=`, `<`, `<=` (numbers when both sides are numbers), `~` / `!~` (regex search),
`in` / `not in` (comma-separated list), a bare `field` (non-empty) or `!field` (empty). The right side may hold
templates (`author_id != {{setup.me.uid}}`).
"""

import hashlib
import json
import re
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

__all__ = [
    "FORMATS",
    "ExtractError",
    "Scope",
    "Where",
    "contains_any",
    "evaluate",
    "extract",
    "fingerprint",
    "lookup",
    "matches",
    "parse_where",
    "regex_any",
    "render",
    "render_text",
    "to_number",
    "to_text",
]

FORMATS = ("auto", "json", "ndjson", "blocks", "text")


class ExtractError(ValueError):
    """A spec, template or filter that cannot work, or an answer that does not fit its spec."""


# --- Values ---------------------------------------------------------------------------------------------------


def lookup(value: object, path: str) -> object:
    """A dotted path into dicts and lists (`data.issues`, `items.0.id`); None when any step is missing."""
    if path in ("", "."):
        return value
    current = value
    for part in path.split("."):
        if isinstance(current, Mapping):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, (list, tuple)):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def to_text(value: object) -> str:
    """How a value reads inside text: None is empty, booleans are `true`/`false`, containers are JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return json.dumps(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def to_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _empty(value: object) -> bool:
    return value is None or value == "" or (isinstance(value, (list, dict, tuple)) and not value)


def fingerprint(value: object) -> str:
    return hashlib.sha256(to_text(value).encode()).hexdigest()[:16]


# --- Scope ------------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class Scope:
    """What templates can name: the record's own fields, and the roots `params`, `setup`, `item`, `parent` and
    `record`, plus the built-ins (`now`, `epoch`, `today`, `cursor`, `floor`, ...). A root shadows a record field of
    the same name; `record.<name>` always reaches the record."""

    record: Mapping[str, object] = field(default_factory=dict)
    roots: Mapping[str, object] = field(default_factory=dict)
    cursor: str = ""
    floor: str = ""
    clock: Callable[[], float] = time.time

    def child(self, record: Mapping[str, object] | None = None, **roots: object) -> Scope:
        return Scope(self.record if record is None else record, {**self.roots, **roots}, self.cursor, self.floor, self.clock)

    def name(self, name: str, arg: str | None = None) -> object:
        builtin = self._builtin(name, arg)
        if builtin is not _NOTHING:
            return builtin
        if arg is not None:
            raise ExtractError(f"{name}:{arg} is not a built-in (built-ins with an argument: days_ago, days_ahead, epoch_ago, iso_ago)")
        head, _, rest = name.partition(".")
        if head == "record":
            return lookup(self.record, rest)
        if head in self.roots:
            return lookup(self.roots[head], rest)
        return lookup(self.record, name)

    def _builtin(self, name: str, arg: str | None) -> object:
        now = self.clock()
        match name:
            case "now":
                return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            case "epoch":
                return str(int(now))
            case "today":
                return datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            case "cursor":
                return self.cursor
            case "floor":
                return self.floor
            case "days_ago" | "days_ahead" | "epoch_ago" | "iso_ago":
                amount = to_number(arg)
                if amount is None and arg:  # days_ago:params.days
                    amount = to_number(self.name(arg))
                if amount is None:
                    raise ExtractError(f"{name} needs a number: {name}:N")
                if name in ("days_ago", "days_ahead"):
                    days = amount if name == "days_ago" else -amount
                    return (datetime.fromtimestamp(now) - timedelta(days=days)).strftime("%Y-%m-%d")
                if name == "epoch_ago":
                    return str(int(now - amount))
                return datetime.fromtimestamp(now - amount, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return _NOTHING


_NOTHING = object()


# --- Template expressions ----------------------------------------------------------------------------------------

_TOKEN = re.compile(r"""\s*(?:(?P<str>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|(?P<num>-?\d+(?:\.\d+)?)(?![\w.])"""
                    r"""|(?P<name>[A-Za-z_@$][\w.\-@$]*)|(?P<op>[()+|:]))""")
_TEMPLATE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)


def _tokens(expr: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        if expr[pos:].strip() == "":
            break
        match = _TOKEN.match(expr, pos)
        if match is None or match.end() == pos:
            raise ExtractError(f"cannot read template {{{{{expr}}}}} at {expr[pos:]!r}")
        kind = match.lastgroup or ""
        text = match.group(kind)
        if kind == "str":
            text = re.sub(r"\\(.)", r"\1", text[1:-1])
        out.append((kind, text))
        pos = match.end()
    return out


class _Parser:
    def __init__(self, expr: str, scope: Scope):
        self.expr = expr
        self.tokens = _tokens(expr)
        self.pos = 0
        self.scope = scope

    def peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.peek()
        if token is None:
            raise ExtractError(f"template {{{{{self.expr}}}}} ends too early")
        self.pos += 1
        return token

    def is_op(self, op: str) -> bool:
        token = self.peek()
        return token is not None and token[0] == "op" and token[1] == op

    def parse(self) -> object:
        value = self.pipe()
        token = self.peek()
        if token is not None:
            raise ExtractError(f"unexpected {token[1]!r} in template {{{{{self.expr}}}}}")
        return value

    def pipe(self) -> object:
        value = self.either()
        while self.is_op("|"):
            self.take()
            kind, name = self.take()
            if kind != "name":
                raise ExtractError(f"expected a filter name after | in {{{{{self.expr}}}}}")
            args: list[str] = []
            while self.is_op(":"):
                self.take()
                args.append(self.take()[1])
            value = _apply_filter(name, args, value)
        return value

    def either(self) -> object:
        value = self.concat()
        while (token := self.peek()) is not None and token == ("name", "or"):
            self.take()
            other = self.concat()
            if _empty(value):
                value = other
        return value

    def concat(self) -> object:
        value = self.atom()
        while self.is_op("+"):
            self.take()
            other = self.atom()
            value = [*value, *other] if isinstance(value, list) and isinstance(other, list) else to_text(value) + to_text(other)
        return value

    def atom(self) -> object:
        kind, text = self.take()
        if kind == "str":
            return text
        if kind == "num":
            return int(text) if re.fullmatch(r"-?\d+", text) else float(text)
        if kind == "op" and text == "(":
            value = self.pipe()
            if not self.is_op(")"):
                raise ExtractError(f"missing ) in template {{{{{self.expr}}}}}")
            self.take()
            return value
        if kind == "name":
            arg = None
            if self.is_op(":"):
                self.take()
                arg = self.take()[1]
            return self.scope.name(text, arg)
        raise ExtractError(f"unexpected {text!r} in template {{{{{self.expr}}}}}")


def _apply_filter(name: str, args: Sequence[str], value: object) -> object:
    text = to_text(value)
    match name:
        case "lower":
            return text.lower()
        case "upper":
            return text.upper()
        case "strip" | "trim":
            return text.strip()
        case "nodot":
            return text.replace(".", "")
        case "int":
            number = to_number(value)
            return int(number) if number is not None else None
        case "float":
            return to_number(value)
        case "str":
            return text
        case "json":
            return json.dumps(value, ensure_ascii=False)
        case "len":
            return len(value) if isinstance(value, (list, dict, str)) else len(text)
        case "first" | "last":
            if not isinstance(value, list):
                return value
            return (value[0] if name == "first" else value[-1]) if value else None
        case "join":
            sep = args[0] if args else ","
            return sep.join(to_text(v) for v in value) if isinstance(value, list) else text
        case "split":
            sep = args[0] if args else ","
            return [part.strip() for part in text.split(sep) if part.strip()]
        case "default":
            return (args[0] if args else "") if _empty(value) else value
        case "replace":
            if len(args) != 2:
                raise ExtractError("replace takes two arguments: replace:'old':'new'")
            return text.replace(args[0], args[1])
        case "truncate":
            limit = int(to_number(args[0]) or 0) if args else 0
            return text if limit <= 0 or len(text) <= limit else text[: limit - 1] + "…"
        case "urlencode":
            return urllib.parse.quote(text, safe="")
    raise ExtractError(f"unknown template filter {name!r}")


def evaluate(expr: str, scope: Scope) -> object:
    """One expression (the inside of `{{...}}`)."""
    return _Parser(expr, scope).parse()


def render(template: object, scope: Scope) -> object:
    """Fill every `{{...}}` in strings (recursively through lists and objects). A string that is exactly one
    expression keeps the value's type."""
    if isinstance(template, str):
        whole = _TEMPLATE.fullmatch(template.strip())
        if whole is not None and template.strip().count("{{") == 1:
            return evaluate(whole.group(1), scope)
        return _TEMPLATE.sub(lambda m: to_text(evaluate(m.group(1), scope)), template)
    if isinstance(template, list):
        return [render(v, scope) for v in template]
    if isinstance(template, dict):
        return {k: render(v, scope) for k, v in template.items()}
    return template


def render_text(template: object, scope: Scope) -> str:
    return to_text(render(template, scope))


# --- Extraction ------------------------------------------------------------------------------------------------

_FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL, "x": re.VERBOSE}


def _flags(spec: Mapping[str, object]) -> int:
    raw = spec.get("flags", "m")
    flags = 0
    for letter in str(raw or ""):
        if letter not in _FLAGS:
            raise ExtractError(f"unknown regex flag {letter!r} (flags: i, m, s, x)")
        flags |= _FLAGS[letter]
    return flags


def _compile(pattern: object, flags: int, where: str) -> re.Pattern[str]:
    if not isinstance(pattern, str):
        raise ExtractError(f"{where} must be a regex string")
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise ExtractError(f"{where}: bad regex {pattern!r}: {exc}") from None


def _json_values(text: str) -> list[object]:
    """Concatenated or newline-separated JSON values."""
    decoder = json.JSONDecoder()
    out: list[object] = []
    pos = 0
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(text):
            return out
        value, pos = decoder.raw_decode(text, pos)
        out.append(value)


def _unwrap(text: str, paths: object) -> str:
    if not paths:
        return text
    candidates = [paths] if isinstance(paths, str) else list(paths) if isinstance(paths, list) else []
    try:
        data = json.loads(text)
    except ValueError:
        return text
    for path in candidates:
        value = lookup(data, str(path))
        if isinstance(value, str):
            return value
    return text


def _field_spec(raw: object, where: str) -> dict[str, object]:
    if isinstance(raw, str):
        return {"source": raw}
    if isinstance(raw, dict):
        return dict(raw)
    raise ExtractError(f"{where} must be a string or an object")


def _post(value: object, spec: Mapping[str, object], where: str) -> object:
    subs = spec.get("sub") or []
    if not isinstance(subs, list):
        raise ExtractError(f"{where}.sub must be a list of [regex, replacement] pairs")
    for pair in subs:
        if not (isinstance(pair, list) and len(pair) == 2):
            raise ExtractError(f"{where}.sub must be a list of [regex, replacement] pairs")
        if value is None:
            continue
        value = _compile(pair[0], re.MULTILINE, f"{where}.sub").sub(str(pair[1]), to_text(value))
    if isinstance(value, str) and spec.get("strip", True):
        value = value.strip()
    if _empty(value) and "default" in spec:
        value = spec["default"]
    kind = spec.get("type")
    if kind in ("int", "float") and value not in (None, ""):
        number = to_number(value)
        value = None if number is None else int(number) if kind == "int" else number
    elif kind == "str":
        value = to_text(value)
    elif kind == "bool":
        value = not _empty(value) and to_text(value).strip().lower() not in ("0", "false", "no", "off")
    return value


def _regex_value(regex: re.Pattern[str], text: str, name: str, spec: Mapping[str, object]) -> object:
    group = spec.get("group")
    if spec.get("all"):
        values = []
        for m in regex.finditer(text):
            values.append(_group(m, name, group))
        return values
    match = regex.search(text)
    return _group(match, name, group) if match else None


def _group(match: re.Match[str], name: str, group: object) -> str | None:
    if isinstance(group, (int, str)) and group != "":
        return match.group(group)
    if name in match.re.groupindex:
        return match.group(name)
    return match.group(1) if match.re.groups else match.group(0)


def _read_fields(fields: Mapping[str, object], base: Mapping[str, object], text: str, *, item: object, blocks: bool,
                 flags: int, where: str) -> dict[str, object]:
    out: dict[str, object] = {}
    for name, raw in fields.items():
        spec = _field_spec(raw, f"{where}.{name}")
        source_field = spec.get("from")
        source_text = to_text(lookup({**base, **out}, str(source_field))) if source_field else text
        if "regex" in spec or (blocks and "path" not in spec):
            pattern = spec.get("regex", spec.get("source"))
            value = _regex_value(_compile(pattern, flags, f"{where}.{name}"), source_text, name, spec)
        else:
            path = spec.get("path", spec.get("source"))
            value = lookup(item if not source_field else lookup({**base, **out}, str(source_field)), str(path))
        value = _post(value, spec, f"{where}.{name}")
        if value is not None or not blocks:  # a block without the field simply lacks it
            out[name] = value
    return out


def extract(text: str, spec: Mapping[str, object] | None = None, scope: Scope | None = None) -> list[dict[str, object]]:
    """Records from one answer. Raises ExtractError for a bad spec or an answer that is not the declared format."""
    spec = dict(spec or {})
    unknown = set(spec) - {"format", "unwrap", "items", "fields", "split", "pattern", "each", "context", "where", "flags"}
    if unknown:
        raise ExtractError(f"unknown extract keys: {', '.join(sorted(unknown))}")
    fmt = str(spec.get("format") or "auto")
    if fmt not in FORMATS:
        raise ExtractError(f"extract format must be one of {', '.join(FORMATS)}, not {fmt!r}")
    flags = _flags(spec)
    body = _unwrap(text, spec.get("unwrap"))
    fields = spec.get("fields") or {}
    if not isinstance(fields, dict):
        raise ExtractError("extract.fields must be an object")
    if fmt == "auto":
        fmt = _guess(body, spec)
    context: dict[str, object] = {}
    raw_context = spec.get("context") or {}
    if not isinstance(raw_context, dict):
        raise ExtractError("extract.context must be an object of regexes")
    if raw_context:
        context = _read_fields(raw_context, {}, body, item=None, blocks=True, flags=flags, where="extract.context")
    records: list[dict[str, object]]
    if fmt == "text":
        records = [{**context, "text": body}]
    elif fmt in ("json", "ndjson"):
        records = _json_records(body, spec, fields, context=context, fmt=fmt, flags=flags)
    else:
        records = _block_records(body, spec, fields, context, flags)
    wheres = [parse_where(w) for w in _strings(spec.get("where"), "extract.where")]
    if wheres:
        base = scope or Scope()
        records = [r for r in records if matches(r, wheres, base.child(r))]
    return records


def _guess(body: str, spec: Mapping[str, object]) -> str:
    if spec.get("split") or spec.get("pattern") or spec.get("each"):
        return "blocks"
    stripped = body.strip()
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
            return "json"
        except ValueError:
            try:
                _json_values(stripped)
                return "ndjson"
            except ValueError:
                pass
    return "blocks" if spec.get("fields") else "text"


def _json_records(body: str, spec: Mapping[str, object], fields: Mapping[str, object], *, context: Mapping[str, object],
                  fmt: str, flags: int) -> list[dict[str, object]]:
    try:
        values = [json.loads(body)] if fmt == "json" else _json_values(body)
    except ValueError as exc:
        raise ExtractError(f"the answer is not {fmt.upper()}: {exc}: {body[:200]!r}") from None
    raw_paths = spec.get("items")
    paths = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else [str(raw_paths)] if raw_paths else [""]
    items: list[object] = []
    for value in values:
        found = next((f for f in (lookup(value, p) for p in paths) if f is not None), None)
        if isinstance(found, list):
            items.extend(found)
        elif found is not None:
            items.append(found)
    records = []
    for item in items:
        record: dict[str, object] = {**context, **(dict(item) if isinstance(item, dict) else {"value": item})}
        record.update(_read_fields(fields, record, to_text(item), item=item, blocks=False, flags=flags, where="extract.fields"))
        records.append(record)
    return records


def _block_records(body: str, spec: Mapping[str, object], fields: Mapping[str, object], context: Mapping[str, object],
                   flags: int) -> list[dict[str, object]]:
    split = spec.get("split")
    blocks = _compile(split, flags, "extract.split").split(body) if split else [body]
    pattern = _compile(spec["pattern"], flags, "extract.pattern") if spec.get("pattern") else None
    each = spec.get("each")
    if each is not None and not isinstance(each, dict):
        raise ExtractError("extract.each must be an object: {\"pattern\": regex, \"from\": field}")
    each_regex = _compile((each or {}).get("pattern"), flags, "extract.each.pattern") if each else None
    records: list[dict[str, object]] = []
    for block in blocks:
        if block is None or not block.strip():
            continue
        record: dict[str, object] = dict(context)
        if pattern is not None:
            match = pattern.search(block)
            if match is None:
                continue
            record.update({k: (v.strip() if isinstance(v, str) else v) for k, v in match.groupdict().items()})
        record.update(_read_fields(fields, record, block, item=None, blocks=True, flags=flags, where="extract.fields"))
        if each_regex is None:
            records.append(record)
            continue
        source = to_text(record.get(str(each["from"]))) if each and each.get("from") else block
        for match in each_regex.finditer(source):
            records.append({**record, **{k: (v.strip() if isinstance(v, str) else v) for k, v in match.groupdict().items()}})
    return records


def _strings(value: object, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ExtractError(f"{where} must be a string or a list of strings")


# --- Filters ----------------------------------------------------------------------------------------------------

_WHERE = re.compile(r"\A\s*(?P<left>\{\{.*?\}\}|[^\s=!<>~]+)\s*(?P<op>==|!=|>=|<=|!~|=|~|>|<)\s*(?P<right>.*?)\s*\Z", re.DOTALL)
_WHERE_IN = re.compile(r"\A\s*(?P<left>\{\{.*?\}\}|\S+)\s+(?P<op>not\s+in|in)\s+(?P<right>.*?)\s*\Z", re.DOTALL)
_WHERE_BARE = re.compile(r"\A\s*(?P<neg>!?)\s*(?P<left>[A-Za-z_][\w.\-]*)\s*\Z")


@dataclass(frozen=True, slots=True)
class Where:
    """One filter: `left op right`. `left` is a field path (or a template); `right` a template."""

    text: str
    left: str
    op: str
    right: str = ""

    def value(self, scope: Scope) -> object:
        return render(self.left, scope) if "{{" in self.left else scope.name(self.left)

    def test(self, scope: Scope) -> bool:
        left = self.value(scope)
        if self.op == "truthy":
            return not _empty(left) and left is not False
        if self.op == "falsy":
            return _empty(left) or left is False
        right = render_text(self.right, scope).strip()
        if len(right) >= 2 and right[0] == right[-1] and right[0] in "'\"":
            right = right[1:-1]
        if self.op in ("in", "not in"):
            options = {o.strip() for o in right.split(",") if o.strip()}
            values = [to_text(v) for v in left] if isinstance(left, list) else [to_text(left)]
            hit = any(v in options for v in values)
            return hit if self.op == "in" else not hit
        if self.op in ("~", "!~"):
            try:
                hit = re.search(right, to_text(left)) is not None
            except re.error as exc:
                raise ExtractError(f"filter {self.text!r}: bad regex: {exc}") from None
            return hit if self.op == "~" else not hit
        a, b = to_number(left), to_number(right)
        if self.op in ("=", "=="):
            return a == b if a is not None and b is not None else to_text(left) == right
        if self.op == "!=":
            return a != b if a is not None and b is not None else to_text(left) != right
        if a is not None and b is not None:
            return _order(self.op, (a > b) - (a < b))
        if to_text(left) == "":
            return False  # a missing value is never greater or smaller than anything
        x = to_text(left)
        return _order(self.op, (x > right) - (x < right))


def _order(op: str, sign: int) -> bool:
    return {">": sign > 0, ">=": sign >= 0, "<": sign < 0, "<=": sign <= 0}[op]


def parse_where(text: str) -> Where:
    """`status = open`, `count > 2`, `author_id != {{setup.me.uid}}`, `emoji in a,b`, `subject ~ (?i)deploy`,
    `isRead`, `!isRead`."""
    if not isinstance(text, str) or not text.strip():
        raise ExtractError("a filter must be a non-empty string")
    if (m := _WHERE.match(text)) is not None:
        return Where(text, m.group("left"), m.group("op"), m.group("right"))
    if (m := _WHERE_IN.match(text)) is not None:
        return Where(text, m.group("left"), " ".join(m.group("op").split()), m.group("right"))
    if (m := _WHERE_BARE.match(text)) is not None:
        return Where(text, m.group("left"), "falsy" if m.group("neg") else "truthy")
    raise ExtractError(f"cannot read filter {text!r} (forms: field=value, field!=value, field>N, field~regex, "
                       "field in a,b, field, !field)")


def matches(record: Mapping[str, object], wheres: Iterable[Where], scope: Scope | None = None) -> bool:
    base = scope or Scope(record)
    return all(w.test(base) for w in wheres)


def _haystack(record: Mapping[str, object], text_field: str) -> str:
    value = lookup(record, text_field) if text_field else None
    return to_text(value) if value is not None else to_text(dict(record))


def contains_any(record: Mapping[str, object], needles: Sequence[str], text_field: str = "text") -> bool:
    """True when there is nothing to look for, or the record's text (or, without that field, the whole record)
    contains any needle, ignoring case."""
    if not needles:
        return True
    hay = _haystack(record, text_field).casefold()
    return any(n.casefold() in hay for n in needles)


def regex_any(record: Mapping[str, object], patterns: Sequence[re.Pattern[str]], text_field: str = "text") -> bool:
    if not patterns:
        return True
    hay = _haystack(record, text_field)
    return any(p.search(hay) for p in patterns)
