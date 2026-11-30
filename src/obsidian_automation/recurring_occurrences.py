"""Write-free #596 occurrence dates for one Core Recurring Definition.

The caller supplies the JST civil date. There is no clock, file/metadata
reader, JS interpreter, Task path builder or writer in this module.
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
import re

# ECMAScript String.trim (e.g. FEFF is whitespace, U+0085 is not).
_JS_WHITESPACE = ("\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
                  "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")


class RecurringPlanError(ValueError):
    """Fixed field diagnosis; never includes a note's title or contents."""


def _text(value: object) -> str:
    return value.strip(_JS_WHITESPACE) if type(value) is str else ""


def _anchor(value: object) -> date:
    if type(value) is date:
        result = value
    else:
        # Core's normalizeDateKey uses the first ten characters of trimmed
        # text; an ISO timestamp is a civil date label, not a timezone conversion.
        key = _text(value)[:10]
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", key):
            raise RecurringPlanError("invalid_anchor")
        try:
            result = date.fromisoformat(key)
        except ValueError:
            raise RecurringPlanError("invalid_anchor") from None
    if result.year < 100:  # JS Date.UTC treats years 0..99 as 1900..1999.
        raise RecurringPlanError("invalid_anchor")
    return result


def _integer(value: object, field: str, low: int, high: int) -> int:
    # JS numbers include integral-valued floats, but true/false are not
    # weekday/ordinal numbers (in Python bool is an int subclass).
    if type(value) not in (int, float) or not low <= value <= high or int(value) != value:
        raise RecurringPlanError(f"invalid_{field}")
    return int(value)


def _number_field(raw: dict[str, object], field: str, default: int, low: int, high: int) -> int:
    value = raw.get(field)
    if value is None or value == "":
        return default
    if type(value) is str:
        text = _text(value)
        if len(text) > 32 or not re.fullmatch(r"[+-]?[0-9]+", text):
            raise RecurringPlanError(f"invalid_{field}")
        value = int(text)
    return _integer(value, field, low, high)


@dataclass(frozen=True, kw_only=True)
class RecurringDefinition:
    """Normalized scalar fields shared by date and Task-content planning."""
    uid: str
    title: str
    enabled: bool
    frequency: str
    anchor: date
    interval: int
    lookahead: int
    weekdays: frozenset[int]
    month_week: int | str | None
    month_weekday: int | None
    start_offset_days: int | None
    due_offset_days: int
    priority: str | None

    def occurs_on(self, day: date) -> bool:
        elapsed = (day - self.anchor).days
        if elapsed < 0:
            return False
        if self.frequency == "daily":
            return elapsed % self.interval == 0
        if self.frequency == "weekly":
            if not self.weekdays:
                return elapsed % (7 * self.interval) == 0
            # Count Monday boundaries, not elapsed seven-day blocks or ISO
            # week numbers (which reset at the year boundary).
            weeks = (elapsed + self.anchor.weekday() - day.weekday()) // 7
            return weeks % self.interval == 0 and day.isoweekday() in self.weekdays
        months = (day.year - self.anchor.year) * 12 + day.month - self.anchor.month
        if months % self.interval:
            return False
        if self.month_week is None:
            return day.day == self.anchor.day  # skip absent 29/30/31; never clamp
        if day.isoweekday() != self.month_weekday:
            return False
        if self.month_week == "last":
            return day.day + 7 > monthrange(day.year, day.month)[1]
        return (day.day - 1) // 7 + 1 == self.month_week

    def occurrences(self, today: date) -> tuple[date, ...]:
        if type(today) is not date or today.year < 100:
            raise RecurringPlanError("invalid_today")
        if not self.enabled:
            return ()
        start = today.toordinal()
        end = start + self.lookahead
        if end > date.max.toordinal():
            raise RecurringPlanError("unsupported_recurring_window")
        candidates = (date.fromordinal(n) for n in range(start, end + 1))
        return tuple(day for day in candidates if self.occurs_on(day))


def normalize_recurring_definition(raw: dict[str, object]) -> RecurringDefinition:
    if type(raw) is not dict or raw.get("type") != "recurring-task":
        raise RecurringPlanError("invalid_recurring_definition")
    uid, title = _text(raw.get("uid")), _text(raw.get("title"))
    if not re.fullmatch(r"rct_[A-Za-z0-9-]+", uid):
        raise RecurringPlanError("invalid_uid")
    if not title:
        raise RecurringPlanError("invalid_title")
    frequency = _text(raw.get("frequency"))
    if frequency not in ("daily", "weekly", "monthly"):
        raise RecurringPlanError("invalid_frequency")
    priority = raw.get("priority")
    if priority not in (None, "") and _text(priority) not in ("high", "medium", "low"):
        raise RecurringPlanError("invalid_priority")
    start_offset = (None if raw.get("start_offset_days") in (None, "") else
                    _number_field(raw, "start_offset_days", 0, -365, 365))

    weekdays = frozenset()
    if "weekdays" in raw:
        days = raw["weekdays"]
        if frequency != "weekly" or type(days) is not list or not 1 <= len(days) <= 7:
            raise RecurringPlanError("invalid_weekdays")
        weekdays = frozenset(_integer(n, "weekdays", 1, 7) for n in days)
        if len(weekdays) != len(days):
            raise RecurringPlanError("invalid_weekdays")
    week = weekday = None
    if "month_week" in raw or "month_weekday" in raw:
        if frequency != "monthly" or "month_week" not in raw or "month_weekday" not in raw:
            raise RecurringPlanError("invalid_month_rule")
        value = raw["month_week"]
        week = "last" if value == "last" else _integer(value, "month_week", 1, 5)
        weekday = _integer(raw["month_weekday"], "month_weekday", 1, 7)
    return RecurringDefinition(
        uid=uid, title=title, enabled=raw.get("enabled") is True, frequency=frequency, anchor=_anchor(raw.get("anchor")),
        interval=_number_field(raw, "interval", 1, 1, 365),
        lookahead=_number_field(raw, "lookahead_days", 7, 0, 90),
        weekdays=weekdays, month_week=week, month_weekday=weekday, priority=_text(priority) or None,
        start_offset_days=start_offset, due_offset_days=_number_field(raw, "due_offset_days", 0, -365, 365),
    )


def plan_recurring_occurrences(definition: dict[str, object], *, today: date) -> tuple[date, ...]:
    """Return sorted generation dates, not UI preview dates or a write receipt.

    Accept ordinary data from a single parsed definition, not an ostensibly
    normalized JS object. The bounded window includes both today and day N.
    """
    return normalize_recurring_definition(definition).occurrences(today)
