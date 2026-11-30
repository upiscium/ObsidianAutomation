"""Private write-ahead intents for subscription postings."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import secrets

from .periodic_create_journal import PendingCreates, _DIGEST
from .periodic_notes import PeriodicNoteError
from .subscription_plans import SubscriptionMonth

_MAX_WITNESS = 512
_MAX_SERIALIZED = 1 + 136 * _MAX_WITNESS  # canonical compact JSON of 512 hash pairs
# Do not load an oversized or wrongly typed persisted column into Python.
_SELECT = "SELECT " + ",".join(
    f"CASE WHEN typeof({col})='text' AND length(CAST({col} AS BLOB))<={size} THEN {col} END"
    for col, size in (("scope", 64), ("before_hash", 64), ("content", 64), ("entries", _MAX_SERIALIZED), ("nonce", 64))
) + " FROM subscription_pending WHERE month=?"


@dataclass(frozen=True, slots=True)
class PendingPosting:
    scope_sha256: str
    before_sha256: str
    content_sha256: str
    entries: tuple[tuple[str, str], ...]
    nonce: str


class PendingPostings:
    """Independent subscription slot table in the periodic-create private DB."""

    def __init__(self, state):
        self._db = PendingCreates(state)
        try:
            with self._db._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS subscription_pending ("
                    "month TEXT PRIMARY KEY, scope TEXT NOT NULL, before_hash TEXT NOT NULL, "
                    "content TEXT NOT NULL, entries TEXT NOT NULL, nonce TEXT NOT NULL)"
                )
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    @staticmethod
    def _key(target):
        if type(target) is not SubscriptionMonth:
            raise PeriodicNoteError("invalid_subscription_target")
        label = target.label
        if type(label) is not str or not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", label) or int(label[:4]) < 100:
            raise PeriodicNoteError("invalid_subscription_target")
        return label

    @staticmethod
    def _validate(scope, before, content, entries):
        if before == content or any(type(x) is not str or not _DIGEST.fullmatch(x)
                                    for x in (scope, before, content)):
            raise PeriodicNoteError("invalid_subscription_intent")
        if type(entries) is not tuple or not 1 <= len(entries) <= _MAX_WITNESS:
            raise PeriodicNoteError("invalid_subscription_intent")
        seen = set()
        for item in entries:
            if (type(item) is not tuple or len(item) != 2
                    or any(type(x) is not str or not _DIGEST.fullmatch(x) for x in item)
                    or item[0] in seen):
                raise PeriodicNoteError("invalid_subscription_intent")
            seen.add(item[0])

    @classmethod
    def _record(cls, row):
        if row is None or len(row) != 5:
            raise PeriodicNoteError("invalid_subscription_intent")
        scope, before, content, raw, nonce = row
        try:
            if type(raw) is not str or len(raw.encode("utf-8")) > _MAX_SERIALIZED:
                raise ValueError
            parsed = json.loads(raw)
            if type(parsed) is not list:
                raise ValueError
            entries = tuple(tuple(x) if type(x) is list else x for x in parsed)
            cls._validate(scope, before, content, entries)
            if type(nonce) is not str or not _DIGEST.fullmatch(nonce):
                raise ValueError
            # Require canonical representation to reject odd or ambiguous rows.
            if json.dumps(parsed, separators=(",", ":")) != raw:
                raise ValueError
            return PendingPosting(scope, before, content, entries, nonce)
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("invalid_subscription_intent") from None

    def get(self, target):
        month = self._key(target)
        try:
            with self._db._connect() as conn:
                row = conn.execute(_SELECT, (month,)).fetchone()
            return self._record(row) if row else None
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def arm(self, target, scope_sha256, before_sha256, content_sha256, entries):
        month = self._key(target)
        self._validate(scope_sha256, before_sha256, content_sha256, entries)
        raw = json.dumps(entries, separators=(",", ":"))
        if len(raw.encode("utf-8")) > _MAX_SERIALIZED:
            raise PeriodicNoteError("invalid_subscription_intent")
        try:
            with self._db._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(_SELECT, (month,)).fetchone()
                if row:
                    conn.execute("COMMIT")
                    return self._record(row), False
                intent = PendingPosting(scope_sha256, before_sha256, content_sha256,
                                        entries, secrets.token_hex(32))
                conn.execute("INSERT INTO subscription_pending VALUES (?,?,?,?,?,?)",
                             (month, scope_sha256, before_sha256, content_sha256, raw, intent.nonce))
                conn.execute("COMMIT")
                return intent, True
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def finish(self, target, intent):
        month = self._key(target)
        if type(intent) is not PendingPosting or type(intent.nonce) is not str or not _DIGEST.fullmatch(intent.nonce):
            raise PeriodicNoteError("invalid_subscription_intent")
        self._validate(intent.scope_sha256, intent.before_sha256, intent.content_sha256, intent.entries)
        raw = json.dumps(intent.entries, separators=(",", ":"))
        try:
            with self._db._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                result = conn.execute(
                    "DELETE FROM subscription_pending WHERE month=? AND scope=? AND before_hash=? "
                    "AND content=? AND entries=? AND nonce=?",
                    (month, intent.scope_sha256, intent.before_sha256, intent.content_sha256, raw, intent.nonce),
                )
                if result.rowcount != 1:
                    raise PeriodicNoteError("subscription_intent_changed")
                conn.execute("COMMIT")
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None
