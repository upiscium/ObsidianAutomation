"""Pure, bounded planner for adding subscription expense lines to Monthly notes."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import re
import unicodedata

from .recurring_frontmatter import read_task_frontmatter
from .subscription_rules import SubscriptionPlanError, normalize_subscription, parse_quote

REGISTRY_ROOT = "96-Global/00-subscription"
MAX_MONTHLY_BYTES = 2 * 1024 * 1024
_MAX_DEFINITIONS = 512
_MAX_LINE = 16 * 1024
_MAX_KEYS = 8192
_MAX_BREAKS = 32_768
_KEY = "[subscription_key::"
_MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")
_CAPTURED_KEY = re.compile(r"[^@\s\[\]]{1,256}@" + _MONTH.pattern)
_HEADING = "# 今月の支出"
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


@dataclass(frozen=True, slots=True)
class SubscriptionPlan:
    path: str
    keys: tuple[str, ...]
    content: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class SubscriptionMonth:
    label: str

    def __post_init__(self):
        if (type(self.label) is not str or not _MONTH.fullmatch(self.label)
                or int(self.label[:4]) < 100):
            _error("invalid_target_month")

    @property
    def path(self) -> str:
        return f"01-MonthlyNote/{self.label[:4]}/{self.label}.md"

    @classmethod
    def select(cls, *, today: date, target_month: str | None = None,
               automatic: bool = True) -> SubscriptionMonth:
        if type(today) is not date or today.year < 100:
            _error("invalid_today")
        if type(automatic) is not bool:
            _error("invalid_mode")
        current = today.isoformat()[:7]
        month = target_month if target_month is not None else (current if automatic else None)
        if month is None:
            _error("target_month_required")
        selected = cls(month)
        if automatic and selected.label != current:
            _error("automatic_month_mismatch")
        return selected


def _error(code: str) -> None:
    raise SubscriptionPlanError(code)


def _monthly(data: bytes, month: str):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SubscriptionPlanError("invalid_monthly_content") from None
    newline = "\r\n" if "\r\n" in text else "\n"
    other = text.replace(newline, "")
    if ("\r" in other or "\n" in other or text.count("\n") > _MAX_BREAKS
            or any(c in text for c in ("\x00", "\x85", "\u2028", "\u2029"))):
        _error("ambiguous_monthly_lines")
    lines = text.split(newline)
    try:
        end = lines.index("---", 1)
        frontmatter = read_task_frontmatter(newline.join(lines[:end + 1]).encode())
    except ValueError:
        raise SubscriptionPlanError("invalid_monthly_frontmatter") from None
    if frontmatter.get("type") != "monthly-review":
        _error("invalid_monthly_type")
    if frontmatter.get("target_month") != month:
        _error("monthly_target_mismatch")
    return text, lines, newline, end + 1


def _posted_keys(text: str) -> set[str]:
    """Core looks throughout the note. Never infer absence from a malformed marker."""
    keys, pos = set(), 0
    while (at := text.find(_KEY, pos)) >= 0:
        start = at + len(_KEY)
        end = text.find("]", start, start + 300)
        key = text[start:end].strip(" \t") if end >= 0 else ""
        if not _CAPTURED_KEY.fullmatch(key) or key in keys or len(keys) >= _MAX_KEYS:
            _error("ambiguous_subscription_key")
        keys.add(key)
        pos = end + 1
    return keys


def _insertion_index(lines: list[str], start: int, *, visible_bullets: list[str] | None = None) -> int:
    # Core uses a column-zero H1 boundary. Don't propose its splice if
    # Markdown context would put a purported heading inside a code/comment.
    heading = end = None
    fence = ""
    comment = None
    for i in range(start, len(lines)):
        line = lines[i]
        marker = _FENCE.fullmatch(line)
        hidden = bool(fence or comment)
        if not comment and marker:
            run, rest = marker.groups()
            if not fence:
                fence = run
            elif run.startswith(fence) and not rest.strip():
                fence = ""
        elif not fence:
            if not comment and (
                "$$" in line or re.fullmatch(r" {0,3}=+[ \t]*", line)
                or re.match(r" {0,3}<(?:/?[A-Za-z]|[?!](?!--))", line)
            ):
                # Don't insert into/display-verify a math/HTML block, or
                # cross a Setext H1 that Core's ATX-only boundary misses.
                _error("ambiguous_expense_heading")
            # These markers sometimes span lines. Refuse ambiguous nesting
            # rather than attempting to implement a full Markdown renderer.
            for match in re.finditer(r"<!--|-->|%%", line):
                token = match[0]
                if comment is None and token != "-->":
                    comment = "-->" if token == "<!--" else "%%"
                elif token == comment:
                    comment = None
                else:
                    _error("ambiguous_expense_heading")
        if line.strip() == _HEADING:
            if hidden or heading is not None or line.rstrip(" \t") != _HEADING:
                _error("ambiguous_expense_heading")
            heading = i
        elif heading is not None and end is None and re.match(r"^ {0,3}#(?:\s|$)", line):
            if hidden or not re.match(r"^#\s+", line):
                _error("ambiguous_expense_heading")
            end = i
        elif (visible_bullets is not None and heading is not None and end is None
              and not hidden and not fence and not comment and line.startswith("- [date:: ")
              and not any(token in line for token in ("<!--", "-->", "%%", "`", "<", ">"))):
            visible_bullets.append(line)
    if heading is None or fence or comment:
        _error("ambiguous_expense_heading")
    if end is None:
        end = len(lines)
    while end > heading + 1 and not lines[end - 1].strip():
        end -= 1
    return end


def _path(path: object) -> str:
    if type(path) is not str or len(path) > 1024:
        _error("invalid_definition_path")
    if (not path.startswith(REGISTRY_ROOT + "/") or not path.endswith(".md")
            or any(not p or p.startswith(".") or p != p.strip() for p in path.split("/"))
            or any(c in '\\:*?"<>|[]#^' or unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in path)
            or len(path.encode()) > 1024 or any(len(p.encode()) > 255 for p in path.split("/"))):
        _error("invalid_definition_path")
    return path


def plan_subscription_postings(
    definitions: dict, *, today: date, monthly_content: bytes,
    target_month: str | None = None, automatic: bool = True, quote: dict | None = None,
) -> SubscriptionPlan:
    """Proposed bytes, not a receipt or a reusable PUT. ``today`` is a JST civil date."""
    if type(definitions) is not dict or len(definitions) > _MAX_DEFINITIONS:
        _error("invalid_definitions")
    if type(today) is not date or today.year < 100:
        _error("invalid_today")
    if type(monthly_content) is not bytes or len(monthly_content) > MAX_MONTHLY_BYTES:
        _error("invalid_monthly_content")
    if type(automatic) is not bool:
        _error("invalid_mode")
    selected_month = SubscriptionMonth.select(today=today, target_month=target_month, automatic=automatic)
    month = selected_month.label
    path = selected_month.path
    unchanged = SubscriptionPlan(path, (), monthly_content)
    if not definitions:
        if automatic:
            return unchanged  # Core need not open a Monthly for an empty registry
        _error("empty_manual_batch")

    items = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    for p in sorted(_path(p) for p in definitions):
        folded = unicodedata.normalize("NFKC", p).casefold()
        if folded in seen_paths:
            _error("ambiguous_subscription_path")
        seen_paths.add(folded)
        raw = definitions[p]
        if type(raw) is not dict:
            _error("invalid_definition")
        sub = normalize_subscription(raw, file_stem=p.rsplit("/", 1)[-1][:-3])
        if sub.id in seen_ids:
            _error("duplicate_subscription_id")
        seen_ids.add(sub.id)
        items.append(sub)

    text, lines, newline, body_start = _monthly(monthly_content, month)
    keys = _posted_keys(text)
    first = date(int(month[:4]), int(month[5:]), 1)
    due_items = []
    for sub in items:
        due = sub.billing_date(first)
        if due is None or (automatic and due > today):
            continue
        key = f"{sub.id}@{month}"
        if key in keys:
            continue
        due_items.append((key, sub, due))
    if not due_items:
        return unchanged
    if len(keys) + len(due_items) > _MAX_KEYS:
        _error("too_many_subscription_keys")
    end = _insertion_index(lines, body_start)
    fx = None
    if any(s.currency == "USD" and s.exchange_rate_mode == "auto" for _, s, _ in due_items):
        if quote is None:
            _error("missing_fx_quote")
        fx = parse_quote(quote, today=today)
    bullets = [s.expense_line(due=d, quote=fx) for _, s, d in due_items]
    if any(len(line.encode()) > _MAX_LINE for line in bullets):
        _error("invalid_expense_line")
    block = ([""] if end > 0 and lines[end - 1].strip() else []) + bullets + [""]
    if len(lines) - 1 + len(block) > _MAX_BREAKS:
        _error("monthly_content_too_large")
    lines[end:end] = block
    content = newline.join(lines).encode("utf-8")
    if len(content) > MAX_MONTHLY_BYTES:
        _error("monthly_content_too_large")
    return SubscriptionPlan(path, tuple(key for key, _, _ in due_items), content)
