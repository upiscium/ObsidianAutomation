"""Local, compare-and-swap storage for periodic note-mode settings."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .note_requests import text_column

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_MODES = frozenset(("off", "dry_run", "on"))
# Keep independently opted-in singletons separate. Never reinterpret a missing
# row as first-use, or initialize/repair another feature's damaged table.
_TABLES = {"periodic":"note_mode_settings", "recurring":"recurring_mode_settings", "subscription":"subscription_mode_settings"}
_MAX_REQUEST = 4096
_TABLE = """CREATE TABLE note_mode_settings (
    feature TEXT PRIMARY KEY, mode TEXT NOT NULL, anchor_local_time TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL, scope TEXT, nonce TEXT NOT NULL)"""
_SELECT = ", ".join((
    text_column("mode", 7), text_column("anchor_local_time", 5),
    "CASE WHEN typeof(interval_seconds)='integer' THEN interval_seconds END",
    f"CASE WHEN scope IS NULL THEN NULL ELSE COALESCE({text_column('scope',64)},'!') END",
    text_column("nonce", 32),
))


class SettingsConflict(Exception):
    def __init__(self, reason: str = "stale_settings") -> None:
        super().__init__(reason)


class SettingsUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ModeRow:
    mode: str
    anchor_local_time: str
    interval_seconds: int
    scope: str | None
    nonce: str


def _valid_cadence(mode: object, anchor: object, interval: object) -> bool:
    return (
        type(mode) is str and mode in _MODES
        and type(anchor) is str and _TIME.fullmatch(anchor) is not None
        and type(interval) is int and 60 <= interval <= 86400
        and interval % 60 == 0 and 86400 % interval == 0
    )


def _valid_values(mode, anchor, interval, scope):
    return _valid_cadence(mode, anchor, interval) and (
        scope is None if mode == "off" else type(scope) is str and _HEX64.fullmatch(scope) is not None)


def _row(values: tuple[Any, ...]) -> ModeRow:
    if len(values) != 5:
        raise SettingsUnavailable("malformed_settings")
    mode, anchor, interval, scope, nonce = values
    if not _valid_values(mode, anchor, interval, scope) or type(nonce) is not str or _NONCE.fullmatch(nonce) is None:
        raise SettingsUnavailable("malformed_settings")
    return ModeRow(mode, anchor, interval, scope, nonce)


class ModeStore:
    def __init__(self, owner: Any, feature: str = "periodic") -> None:
        if type(feature) is not str or feature not in _TABLES:
            raise ValueError("unsupported_feature")
        self.feature = feature
        self._table = _TABLES[feature]
        self._schema = _TABLE.replace("note_mode_settings", self._table, 1)
        self.path = Path(owner.state) / "snapshot.sqlite3"
        self._secret = secrets.token_bytes(32)
        try:
            self._identity = self._file_identity()
        except OSError:
            raise SettingsUnavailable("settings_unavailable") from None
        with self._db(write=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? LIMIT 1", (self._table,)).fetchone():
                db.execute(self._schema)
                db.execute(f"INSERT INTO {self._table} VALUES (?, 'off', '00:00', 3600, NULL, ?)",
                           (feature, secrets.token_hex(16)))
            self._get(db)  # a missing/invalid existing singleton is not an initial Off

    def _file_identity(self):
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SettingsUnavailable("settings_unavailable")
        return info.st_dev, info.st_ino

    @contextmanager
    def _db(self, *, write: bool):
        # Snapshot owns the process lock and database. Never create it, follow a
        # replacement, or leave a transaction/connection open in an HTTP handler.
        uri = self.path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
        try:
            if self._file_identity() != self._identity:
                raise SettingsUnavailable()
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                if write:
                    db.execute("PRAGMA synchronous=FULL")
                with db:  # commit on success; roll back on conflict, validation or storage error
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    if self._file_identity() != self._identity:
                        raise SettingsUnavailable()
                    yield db
        except (OSError, sqlite3.Error):
            raise SettingsUnavailable("settings_unavailable") from None

    def _get(self, db) -> ModeRow:
        # This is a new, private schema. Reject (rather than execute) a different
        # definition or an attached trigger. Limit both row count and value bytes.
        if (db.execute("SELECT sql=? FROM sqlite_master WHERE type='table' AND name=?",
                       (self._schema,self._table)).fetchone() != (1,)
                or db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
                              (self._table,)).fetchone()
                or db.execute(f"SELECT 1 FROM {self._table} LIMIT 1 OFFSET 1").fetchone()):
            raise SettingsUnavailable("malformed_settings")
        values = db.execute(f"SELECT {_SELECT} FROM {self._table} WHERE feature=?", (self.feature,)).fetchone()
        if values is None:
            raise SettingsUnavailable("malformed_settings")
        return _row(values)

    def read(self) -> ModeRow:
        with self._db(write=False) as db:
            return self._get(db)

    def save(self, previous: ModeRow, *, mode: str, anchor_local_time: str, interval_seconds: int, scope: str | None) -> ModeRow:
        if type(previous) is not ModeRow or not _valid_values(mode, anchor_local_time, interval_seconds, scope):
            raise ValueError("invalid_settings")
        desired = (mode, anchor_local_time, interval_seconds, scope)
        with self._db(write=True) as db:
            current = self._get(db)
            if current != previous:
                raise SettingsConflict()
            if desired == (current.mode, current.anchor_local_time, current.interval_seconds, current.scope):
                return current
            result = ModeRow(*desired, secrets.token_hex(16))
            db.execute(f"UPDATE {self._table} SET mode=?, anchor_local_time=?, interval_seconds=?, "
                       "scope=?, nonce=? WHERE feature=?", (*desired, result.nonce, self.feature))
            return result

    def revision(self, row: ModeRow, current_source: tuple[Any, Any] | None) -> str:
        if type(row) is not ModeRow:
            raise ValueError("invalid_settings")
        try:
            encoded = json.dumps([self.feature, row.mode, row.anchor_local_time, row.interval_seconds,
                                  row.scope, row.nonce, current_source], separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError):
            raise ValueError("invalid_source") from None
        return hmac.new(self._secret, encoded, hashlib.sha256).hexdigest()


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("invalid_request")
        result[key] = value
    return result


def parse_mode_request(raw: bytes) -> dict[str, object]:
    if type(raw) is not bytes or len(raw) > _MAX_REQUEST:
        raise ValueError("invalid_request")
    try:
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise ValueError("invalid_request") from None
    keys = {"revision", "mode", "anchor_local_time", "interval_seconds"}
    if type(value) is not dict or set(value) != keys:
        raise ValueError("invalid_request")
    if type(value["revision"]) is not str or _HEX64.fullmatch(value["revision"]) is None:
        raise ValueError("invalid_request")
    if not _valid_cadence(value["mode"], value["anchor_local_time"], value["interval_seconds"]):
        raise ValueError("invalid_request")
    return value
