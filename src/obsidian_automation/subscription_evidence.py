"""Bounded, private readback verification for planned subscription bullets.

This deliberately recognizes only exact column-zero planner lines in the
visible expense section. It is not a general Markdown parser.
"""
from __future__ import annotations

import hashlib
import re

from .subscription_plans import MAX_MONTHLY_BYTES, SubscriptionMonth, SubscriptionPlan, _insertion_index, _monthly, _posted_keys
from .subscription_rules import SubscriptionPlanError

_MAX_WITNESSES = 512
_MAX_LINE = 16 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")
_BULLET_KEY = re.compile(r"\[subscription_key:: ([^\]\r\n]{1,264})\]")


def _error(code: str) -> None:
    raise SubscriptionPlanError(code)


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _observations(body, month):
    if type(month) is not SubscriptionMonth or type(body) is not bytes or len(body) > MAX_MONTHLY_BYTES:
        _error("invalid_subscription_evidence")
    text, lines, _, start = _monthly(body, month.label)
    all_keys = {_sha(k) for k in _posted_keys(text)}  # duplicates anywhere fail
    bullets = []
    _insertion_index(lines, start, visible_bullets=bullets)
    visible = {}
    for line in bullets:
        m = _BULLET_KEY.search(line)
        if m and len(line.encode()) <= _MAX_LINE:
            visible[_sha(m[1])] = _sha(line)
    return all_keys, visible


def planned_entries(plan: SubscriptionPlan, month: SubscriptionMonth) -> tuple[tuple[str, str], ...]:
    """Hash exactly this fresh planner's emitted entries, not arbitrary input text."""
    if (type(plan) is not SubscriptionPlan or type(month) is not SubscriptionMonth or plan.path != month.path
            or type(plan.keys) is not tuple or not 1 <= len(plan.keys) <= _MAX_WITNESSES
            or any(type(k) is not str or len(k) > 264 or not k.endswith("@" + month.label) for k in plan.keys)
            or len(set(plan.keys)) != len(plan.keys)):
        _error("invalid_subscription_evidence")
    _, visible = _observations(plan.content, month)
    try:
        return tuple((key, visible[key]) for key in map(_sha, plan.keys))
    except KeyError:
        raise SubscriptionPlanError("invalid_subscription_evidence") from None


def classify_entries(body: bytes, month: SubscriptionMonth, entries) -> str:
    """'matching', 'absent' or 'conflict'; malformed or ambiguous input raises."""
    if type(entries) is not tuple or not 1 <= len(entries) <= _MAX_WITNESSES:
        _error("invalid_subscription_evidence")
    expected = {}
    for item in entries:
        if (type(item) is not tuple or len(item) != 2 or
                any(type(x) is not str or not _HEX.fullmatch(x) for x in item) or
                item[0] in expected):
            _error("invalid_subscription_evidence")
        expected[item[0]] = item[1]
    all_keys, visible = _observations(body, month)
    if expected.keys().isdisjoint(all_keys):
        return "absent"
    return "matching" if all(visible.get(k) == v for k, v in expected.items()) else "conflict"
