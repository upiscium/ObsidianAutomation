"""Pure #596 billing rules for the supported scalar inputs of Core b447e0c."""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
import re
import unicodedata

from .recurring_occurrences import _JS_WHITESPACE  # same pinned Core String.trim contract

_MAX_SAFE = (1 << 53) - 1
_SOURCE = "frankfurter-v2"
_BASIS = "frankfurter_daily_reference"
_NUMBER = re.compile(
    r"[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,2})?")


class SubscriptionPlanError(ValueError):
    """A fixed, non-sensitive subscription validation diagnosis."""


def _fail(code: str):
    raise SubscriptionPlanError(code)


def _text(v: object, code: str) -> str:
    if type(v) is not str or len(v) > 1024:
        _fail(code)
    # Core permits a line break and ']' in a display value. Keep its
    # substitutions, but don't introduce a second nested Dataview field.
    v = v.replace("\r\n", " ").replace("\n", " ").replace("]", "）").strip(_JS_WHITESPACE)
    if any(c == "[" or unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in v):
        _fail(code)
    return v


def _decimal(v: object, code: str, *, positive: bool = False) -> Decimal:
    if type(v) not in (int, float, str) or (type(v) is int and abs(v) > _MAX_SAFE):
        _fail(code)
    token = str(v)
    if len(token) > 64 or not _NUMBER.fullmatch(token.strip(_JS_WHITESPACE)):
        _fail(code)
    try:
        value = Decimal(token.strip(_JS_WHITESPACE).replace(",", ""))
        shortest = Decimal(str(float(value)))
    except (OverflowError, InvalidOperation, ValueError):
        _fail(code)
    # Never bill an amount whose decimal input got rounded to another
    # JS Number. Use that Number's shortest decimal, not its binary ratio.
    if value != shortest or not 0 <= value <= _MAX_SAFE or (positive and not value):
        _fail(code)
    if shortest.as_tuple().exponent < -18:
        _fail(code)
    return shortest if shortest else Decimal(0)


def _bounded_int(value, low, high, code):
    d = _decimal(value, code)
    if d != int(d) or not low <= d <= high:
        _fail(code)
    return int(d)


@dataclass(frozen=True)
class FxQuote:
    rate: Decimal
    reference_date: date


@dataclass(frozen=True)
class Subscription:
    id: str
    enabled: bool
    currency: str
    exchange_rate_mode: str
    name: str
    amount: Decimal | None
    cycle: str | None
    start_date: date | None
    day: int | None
    interval_months: int | None
    payment_month: int | None
    category: str
    manual_rate: Decimal | None

    def billing_date(self, month: date) -> date | None:
        if type(month) is not date or month.day != 1 or month.year < 100:
            _fail("invalid_month")
        if not self.enabled:
            return None
        assert self.start_date is not None and self.cycle is not None and self.day is not None
        delta = (month.year - self.start_date.year) * 12 + month.month - self.start_date.month
        if delta < 0:
            return None
        if self.cycle == "yearly" and month.month != self.payment_month:
            return None
        if self.cycle == "interval" and delta % (self.interval_months or 1):
            return None
        if self.cycle not in ("monthly", "yearly", "interval"):
            _fail("invalid_cycle")
        return date(month.year, month.month, min(self.day, monthrange(month.year, month.month)[1]))

    def expense_line(self, *, due: date, quote: FxQuote | None) -> str:
        if type(due) is not date or self.billing_date(due.replace(day=1)) != due or self.amount is None:
            _fail("invalid_due_date")
        amount = self.amount
        if self.currency == "JPY":
            yen = amount
        elif self.exchange_rate_mode == "manual":
            assert self.manual_rate is not None
            yen = _yen(amount, self.manual_rate)
            basis = "manual_estimate"
            rate_text = _fmt(self.manual_rate)
        else:
            if type(quote) is not FxQuote:
                _fail("missing_fx_quote")
            yen = _yen(amount, quote.rate)
            rate_text = _fmt(quote.rate)
            basis = _BASIS
        line = (f"- [date:: {due.isoformat()}] [expense:: {_fmt(yen)}] "
                f"[cat:: {self.category}] [memo:: {self.name}] "
                f"[subscription_key:: {self.id}@{due.isoformat()[:7]}]")
        if self.currency == "USD":
            line += (f" [original_amount:: {_fmt(amount)}] [original_currency:: USD] "
                     f"[exchange_rate_jpy_per_usd:: {rate_text}] [exchange_rate_basis:: {basis}]")
            if self.exchange_rate_mode == "auto":
                assert quote is not None
                line += (f" [exchange_rate_source:: {_SOURCE}] "
                         f"[exchange_rate_date:: {quote.reference_date.isoformat()}]")
        return line


def _cents(amount: Decimal) -> int:
    n, d = amount.as_integer_ratio()
    cents, rem = divmod(100 * n, d)
    # Core first validates the Number of cents and converts it to BigInt.
    binary_cents = float(amount) * 100
    if rem or cents > _MAX_SAFE or round(binary_cents) != cents or abs(binary_cents - cents) > 1e-7:
        _fail("invalid_amount")
    return cents


def _yen(amount: Decimal, rate: Decimal) -> Decimal:
    cents = _cents(amount)
    n, d = rate.as_integer_ratio()
    result = (cents * n + 100 * d - 1) // (100 * d)
    if result > _MAX_SAFE:
        _fail("amount_out_of_range")
    return Decimal(result)


def _fmt(v: Decimal) -> str:
    # JS String(number) uses a fixed representation down to 1e-6.
    text = format(v, "e" if v and v.adjusted() < -6 else "f")
    digits, sep, exponent = text.partition("e")
    if "." in digits:
        digits = digits.rstrip("0").rstrip(".")
    return digits + sep + exponent


def normalize_subscription(raw: dict, *, file_stem: str) -> Subscription:
    if type(raw) is not dict or raw.get("type") != "subscription":
        _fail("invalid_subscription")
    ident_raw = raw.get("subscription_id")
    if ident_raw is None:
        ident_raw = raw.get("id", "")
    if type(ident_raw) is not str or len(ident_raw) > 256:
        _fail("invalid_id")
    ident = ident_raw.strip(_JS_WHITESPACE)
    if (not ident or any(c.isspace() or c in "@[]\ufeff" or unicodedata.category(c) in ("Cc", "Cs") for c in ident)):
        _fail("invalid_id")
    enabled_raw = raw.get("enabled")
    if enabled_raw is not None and (type(enabled_raw) not in (bool, str)
                                    or (type(enabled_raw) is str and len(enabled_raw) > 32)):
        _fail("invalid_enablement")
    enabled = enabled_raw is True or (type(enabled_raw) is str and enabled_raw.lower() == "true")
    if not enabled:
        return Subscription(ident, False, "JPY", "manual", "", None, None, None, None, None, None, "", None)
    name = _text(file_stem if raw.get("name") is None else raw["name"], "invalid_name")
    if not name:
        _fail("invalid_name")
    currency = raw.get("currency", "JPY")
    if type(currency) is not str or len(currency) > 32 or currency.strip(_JS_WHITESPACE).upper() not in ("JPY", "USD"):
        _fail("invalid_currency")
    currency = currency.strip(_JS_WHITESPACE).upper()
    mode = raw.get("exchange_rate_mode", "manual")
    if type(mode) is not str or len(mode) > 32 or mode.strip(_JS_WHITESPACE).lower() not in ("auto", "manual"):
        _fail("invalid_exchange_rate_mode")
    mode = mode.strip(_JS_WHITESPACE).lower()
    amount = _decimal(raw.get("amount"), "invalid_amount")
    cycle = "monthly" if raw.get("cycle") is None else raw["cycle"]
    if type(cycle) is not str or len(cycle) > 32:
        _fail("invalid_cycle")
    cycle = cycle.strip(_JS_WHITESPACE).lower()
    if cycle not in ("monthly", "yearly", "interval"):
        _fail("invalid_cycle")
    ym = raw.get("start")
    if type(ym) is date:
        start = ym.replace(day=1)
    elif type(ym) is str and re.fullmatch(r"[0-9]{4}-(?:0?[1-9]|1[0-2])", ym) and int(ym[:4]) >= 100:
        start = date(int(ym[:4]), int(ym[5:]), 1)
    else:
        _fail("invalid_start_date")
    if start.year < 100:
        _fail("invalid_start_date")
    day = _bounded_int(raw.get("billing_day", 1), 1, 31, "invalid_billing_day")
    interval = (_bounded_int(raw.get("interval_months"), 1, _MAX_SAFE, "invalid_interval")
                if cycle == "interval" else None)
    payment_month = (_bounded_int(raw.get("payment_month"), 1, 12, "invalid_payment_month")
                     if cycle == "yearly" else None)
    category = (_text(raw["category"], "invalid_category") if raw.get("category") is not None else "") or "サブスク"
    manual_rate = None
    if currency == "JPY":
        if mode != "manual":
            _fail("invalid_exchange_rate_mode")
    elif mode == "manual":
        manual_rate = _decimal(raw.get("exchange_rate_jpy_per_usd"), "invalid_fx_rate", positive=True)
        _yen(amount, manual_rate)
    else:
        _cents(amount)
    return Subscription(ident, True, currency, mode, name, amount, cycle, start, day,
                        interval, payment_month, category, manual_rate)


def parse_quote(raw: dict, *, today: date) -> FxQuote:
    if type(raw) is not dict or raw.get("base") != "USD" or raw.get("quote") != "JPY":
        _fail("invalid_fx_pair")
    if type(raw.get("rate")) not in (int, float):
        _fail("invalid_fx_rate")
    rate = _decimal(raw.get("rate"), "invalid_fx_rate", positive=True)
    if type(today) is not date or today.year < 100:
        _fail("invalid_today")
    stamp = raw.get("date")
    if type(stamp) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", stamp):
        _fail("invalid_fx_date")
    try:
        ref = date.fromisoformat(stamp)
    except ValueError:
        raise SubscriptionPlanError("invalid_fx_date") from None
    age = (today - ref).days
    if age < 0:
        _fail("future_fx_quote")
    if age > 7:
        _fail("stale_fx_quote")
    return FxQuote(rate=rate, reference_date=ref)
