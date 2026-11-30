"""Small, deliberately bounded reader for Obsidian Core flat frontmatter."""

import json
import re
from datetime import date

_ERROR = "invalid_frontmatter"
_MAX_NOTE = 64 * 1024
_MAX_HEADER = 16 * 1024
_MAX_ITEMS = 128
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_INT = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_MONEY_DECIMAL = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]{1,2})?|[eE][+-]?[0-9]{1,2})",
    re.ASCII,
)
_SAFE = re.compile(r"^[\w./+ -]+$", re.UNICODE)
# Unquoted YAML numbers outside our integer grammar are not plain strings.
# In particular, a numeric title must not become the title of a generated Task.
_OTHER_NUMBER = re.compile(
    r"[+-]?(?:[0-9][0-9_.]*(?:e[+-]?[0-9_]+)?|\.[0-9_]+(?:e[+-]?[0-9_]+)?"
    r"|0(?:x[0-9a-f_]+|b[01_]+|o[0-7_]+)|\.(?:nan|inf))", re.ASCII | re.I)


class RecurringFrontmatterError(ValueError):
    """Frontmatter is malformed or outside the supported safe subset."""

    def __init__(self) -> None:
        super().__init__(_ERROR)


def _fail():
    raise RecurringFrontmatterError()


def _unquoted(text: str, delimiter: str):
    """Find separators only outside single-quoted and JSON-quoted strings."""
    quote, escaped = None, False
    for pos, ch in enumerate(text):
        if escaped:
            escaped = False
        elif ch == "\\" and quote == '"':
            escaped = True
        elif quote:
            if ch == quote:
                quote = None  # adjacent single quotes close and reopen
        elif ch in "\"'":
            quote = ch
        elif ch == delimiter:
            yield pos
    if quote:
        _fail()


def _uncomment(text: str) -> str:
    for pos in _unquoted(text, "#"):
        if pos == 0 or text[pos - 1] in " \t":
            return text[:pos].strip(" \t")
    return text.strip(" \t")


def _scalar(text: str, *, allow_money_decimal: bool = False):
    text = text.strip(" \t")
    if not text or text in ("null", "~"):
        return None
    if text[0] in "[{&*!>|":
        _fail()
    if text.startswith('"'):
        try:
            value = json.loads(text)
        except (ValueError, TypeError):
            _fail()
        if type(value) is not str:
            _fail()
        try:
            value.encode("utf-8")  # reject unpaired JSON surrogate escapes
        except UnicodeEncodeError:
            _fail()
        return value
    if text.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", text):
            _fail()
        return text[1:-1].replace("''", "'")
    if text in ("true", "false"):
        return text == "true"
    if _INT.fullmatch(text):
        if len(text) > 16:
            _fail()
        return int(text)
    if allow_money_decimal and len(text) <= 64 and _MONEY_DECIMAL.fullmatch(text):
        return text
    if allow_money_decimal:
        _fail()  # all other plain money tokens are outside the supported grammar
    if _DATE.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            _fail()
    if text.lower() in ("yes", "no", "on", "off", "null", "true", "false") or _OTHER_NUMBER.fullmatch(text):
        _fail()
    if text == "-" or text.startswith("- ") or text.startswith("--- "):
        _fail()
    if not _SAFE.fullmatch(text):
        _fail()
    return text


def _read_frontmatter(body: bytes, *, subscription: bool) -> dict[str, object]:
    if type(body) is not bytes or len(body) > _MAX_NOTE:
        _fail()
    if body.startswith(b"\xef\xbb\xbf"):
        body = body[3:]
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        _fail()
    if any((ord(c) < 32 and c not in "\r\n\t") or ord(c) == 127 for c in text):
        _fail()
    text = text.replace("\r\n", "\n")
    if "\r" in text or any(c in text for c in ("\u0085", "\u2028", "\u2029")):
        _fail()
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        if text.lstrip().startswith("---"):
            _fail()  # ambiguous opening fence, never silently skip a possible definition
        return {}
    total = 0
    end = None
    for i, line in enumerate(lines[1:], 1):
        total += len(line.encode("utf-8")) + 1
        if total > _MAX_HEADER:
            _fail()
        if line == "---":
            end = i
            break
    if end is None:
        _fail()
    result: dict[str, object] = {}
    i = 1
    while i < end:
        line = lines[i]
        i += 1
        if not line.strip(" \t") or line.lstrip(" \t").startswith("#"):
            continue
        if line[:1].isspace():
            _fail()
        if ":" not in line:
            _fail()
        key, raw = line.split(":", 1)
        if (not _KEY.fullmatch(key) or key in result or (raw and raw[0] not in " \t")
                or len(result) >= _MAX_ITEMS):
            _fail()
        raw = _uncomment(raw)
        if not raw:
            # YAML block lists are supported only as a sequence of flat scalars.
            items = []
            indent = "  - " if i < end and lines[i].startswith("  - ") else "- "
            while i < end and lines[i].startswith(indent):
                if len(items) >= _MAX_ITEMS:
                    _fail()
                items.append(_scalar(_uncomment(lines[i][len(indent):])))
                i += 1
            result[key] = items if items else None
        elif raw.startswith("["):
            if not raw.endswith("]"):
                _fail()
            inner = raw[1:-1].strip(" \t")
            if not inner:
                result[key] = []
            else:
                items, start = [], 0
                for pos in _unquoted(inner, ","):
                    if len(items) >= _MAX_ITEMS - 1 or not inner[start:pos].strip(" \t"):
                        _fail()
                    items.append(_scalar(inner[start:pos]))
                    start = pos + 1
                if not inner[start:].strip(" \t"):
                    _fail()
                items.append(_scalar(inner[start:]))
                result[key] = items
        else:
            result[key] = _scalar(
                raw, allow_money_decimal=subscription and key in ("amount", "exchange_rate_jpy_per_usd")
            )
    if "type" in result and type(result["type"]) is not str:
        _fail()
    return result


def read_task_frontmatter(body: bytes) -> dict[str, object]:
    return _read_frontmatter(body, subscription=False)


def read_subscription_frontmatter(body: bytes) -> dict[str, object]:
    return _read_frontmatter(body, subscription=True)
