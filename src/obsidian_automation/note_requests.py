"""Durable idempotency keys for manual note jobs. No remote reads, writes or reconciliation."""
from __future__ import annotations

from contextlib import closing
from datetime import date
import json
import re
import sqlite3

MAX_REQUESTS = 16384  # per feature; never evict an old ID to admit a new one
_ID = re.compile(r"[0-9a-f]{32}")


class RequestConflict(Exception):
    """Closed admission-refusal code; never include another request's data."""


class RequestsUnavailable(Exception):
    pass


def valid_request_id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def require_civil_day(target):
    """Canonical server-assigned date, including validation when a durable row is read."""
    try:
        day = date.fromisoformat(target)
    except (TypeError, ValueError):
        raise RequestsUnavailable() from None
    if day.isoformat() != target or day.year < 100:
        raise RequestsUnavailable()


def parse_request_body(raw: bytes, keys: set[str]) -> dict:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("invalid_request")
        return obj

    if type(raw) is not bytes or not 0 < len(raw) <= 256:
        raise ValueError("invalid_request")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if type(data) is not dict or set(data) != keys or not valid_request_id(data["request_id"]):
        raise ValueError("invalid_request")
    return data


def text_column(name, limit):
    return f"CASE WHEN typeof({name})='text' AND length(CAST({name} AS BLOB))<={limit} THEN {name} END"


def count_column(name):
    # NULL is meaningful (no evidence). Malformed values must not be mistaken for NULL.
    return f"CASE WHEN {name} IS NULL THEN NULL WHEN typeof({name})='integer' THEN {name} ELSE -1 END"


class NoteRequests:
    """One feature's fixed schema in Snapshot's existing private DB, under its sole process ownership.

    Concrete jobs supply only code constants for SQL identifiers. Short independent
    connections let an in-flight duplicate read the admission while DAV holds the Job fence.
    """
    table: str
    target_column: str
    fields: tuple[str, ...]    # includes status
    schema: str
    select_columns: str       # scope, bound target, bounded public result fields
    queued: tuple
    running: tuple
    interrupted: tuple

    def __init__(self, owner, *, enabled):
        self._uri = (owner.state / "snapshot.sqlite3").resolve().as_uri()
        self._set = ",".join(f"{name}=?" for name in self.fields)
        with owner._lock, owner.db as db:
            if enabled:
                db.execute(self.schema)
            elif not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (self.table,)).fetchone():
                return
            # A previous process can no longer be running under Snapshot's flock.
            db.execute(f"UPDATE {self.table} SET {self._set} WHERE status IN ('queued','running')", self.interrupted)

    def _connect(self, mode):
        return sqlite3.connect(self._uri + "?mode=" + mode, uri=True, timeout=1.0)

    def _project(self, request_id, target, fields):
        raise NotImplementedError

    def _find(self, db, request_id, scope, *, admission, expected=None):
        row = db.execute(f"SELECT {self.select_columns} FROM {self.table} WHERE request_id=?", (request_id,)).fetchone()
        if row is None:
            return None
        if row[0] != scope or (expected is not None and expected != row[1]):
            if admission:
                raise RequestConflict("request_conflict")
            return None  # do not disclose a receipt from another scope
        return self._project(request_id, row[1], row[2:])

    def lookup(self, request_id, scope, *, admission=False, expected=None):
        with closing(self._connect("ro")) as db:
            return self._find(db, request_id, scope, admission=admission, expected=expected)

    def claim(self, request_id, scope, target, *, expected):
        with closing(self._connect("rw")) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            old = self._find(db, request_id, scope, admission=True, expected=expected)
            if old is not None:
                return old, False
            if db.execute(f"SELECT 1 FROM {self.table} LIMIT 1 OFFSET ?", (MAX_REQUESTS - 1,)).fetchone():
                raise RequestConflict("receipt_capacity")
            columns = ("request_id", "scope", self.target_column, *self.fields)
            db.execute(f"INSERT INTO {self.table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                       (request_id, scope, target, *self.queued))
            return self._project(request_id, target, self.queued), True

    def transition(self, request_id, scope, target, previous, fields):
        if (previous not in ("queued", "running")
                or (previous == "queued" and fields not in (self.running, self.interrupted))
                or (previous == "running" and fields[0] in ("running", "queued"))):
            raise RequestsUnavailable()  # a terminal receipt can never grant another start
        self._project(request_id, target, fields)  # same closed result contract at write and read
        with closing(self._connect("rw")) as db, db:
            row = db.execute(f"UPDATE {self.table} SET {self._set} "
                             f"WHERE request_id=? AND scope=? AND {self.target_column}=? AND status=?",
                             (*fields, request_id, scope, target, previous))
            if row.rowcount != 1:
                raise RequestsUnavailable()

    def start(self, request_id, scope, target):
        self.transition(request_id, scope, target, "queued", self.running)

    def interrupt(self, request_id, scope, target, previous):
        self.transition(request_id, scope, target, previous, self.interrupted)
