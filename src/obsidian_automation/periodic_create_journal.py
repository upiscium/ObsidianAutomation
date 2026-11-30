"""Private, local write-ahead intents for periodic note creation."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
from hashlib import sha256

from .periodic_notes import PeriodicNoteError, PeriodicTarget
from .recurring_task_plans import RecurringTarget

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_DB = "periodic-create.sqlite3"
_RECURRING_COLUMNS = ",".join(
    f"CASE WHEN typeof({col})='text' AND length(CAST({col} AS BLOB))={size} THEN {col} END"
    for col, size in (("role", len("recurring:") + 64), ("day", 10), ("scope", 64), ("content", 64), ("nonce", 64)))


@dataclass(frozen=True)
class PendingCreate:
    scope_sha256: str
    content_sha256: str
    nonce: str


class PendingCreates:
    """One durable intent slot per target, stored only in trusted private state."""

    def __init__(self, state: Path):
        try:
            self._state = Path(state).absolute()
            self._check_state()
            db = self._state / _DB
            try:
                fd = os.open(db, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                             getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            self._check_db()
            # Re-fsync even after an interrupted first use or a concurrent
            # initializer: the DB name must be durable before a PUT is allowed.
            directory = os.open(self._state, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            with self._connect() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS pending ("
                             "role TEXT NOT NULL, day TEXT NOT NULL, "
                             "scope TEXT NOT NULL, content TEXT NOT NULL, nonce TEXT NOT NULL, "
                             "PRIMARY KEY(role, day))")
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def _check_state(self):
        info = self._state.lstat()
        if (self._state.resolve(strict=True) != self._state
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise PeriodicNoteError("periodic_intent_state_unsafe")

    def _check_db(self):
        info = (self._state / _DB).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise PeriodicNoteError("periodic_intent_state_unsafe")

    @contextmanager
    def _connect(self):
        self._check_state()
        self._check_db()
        uri = (self._state / _DB).as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise PeriodicNoteError("periodic_intent_state_unsafe")
            conn.execute("PRAGMA synchronous=FULL")
            with conn:
                yield conn

    @staticmethod
    def _key(target):
        if type(target) is PeriodicTarget:
            return target.role, target.day.isoformat()
        if type(target) is RecurringTarget:
            digest = sha256(target.uid.lower().encode("ascii")).hexdigest()
            return "recurring:" + digest, target.occurrence.isoformat()
        raise PeriodicNoteError("invalid_periodic_target")

    @staticmethod
    def _validate(scope, content):
        if (type(scope) is not str or type(content) is not str
                or not _DIGEST.fullmatch(scope) or not _DIGEST.fullmatch(content)):
            raise PeriodicNoteError("invalid_periodic_intent")

    @classmethod
    def _record(cls, row):
        scope, content, nonce = row
        cls._validate(scope, content)
        if type(nonce) is not str or not _DIGEST.fullmatch(nonce):
            raise PeriodicNoteError("invalid_periodic_intent")
        return PendingCreate(scope, content, nonce)

    def get(self, target: PeriodicTarget | RecurringTarget) -> PendingCreate | None:
        role, day = self._key(target)
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT scope, content, nonce FROM pending "
                                   "WHERE role=? AND day=?", (role, day)).fetchone()
            return self._record(row) if row else None
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def recurring(self, limit: int = 9) -> list[tuple[str, date, PendingCreate]]:
        """One bounded primary-key range. Never load a malformed large column into Python."""
        if type(limit) is not int or not 1 <= limit <= 9:
            raise PeriodicNoteError("invalid_periodic_intent")
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT {_RECURRING_COLUMNS} FROM pending "
                    "WHERE role GLOB 'recurring:*' ORDER BY role,day LIMIT ?", (limit,)
                ).fetchall()
            result = []
            for role, day, scope, content, nonce in rows:
                match = re.fullmatch(r"recurring:([0-9a-f]{64})", role) if type(role) is str else None
                if not match or type(day) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                    raise PeriodicNoteError("invalid_periodic_intent")
                parsed = date.fromisoformat(day)
                if parsed.year < 100 or parsed.isoformat() != day:
                    raise PeriodicNoteError("invalid_periodic_intent")
                result.append((match.group(1), parsed, self._record((scope, content, nonce))))
            return result
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def arm(self, target: PeriodicTarget | RecurringTarget, scope_sha256: str,
            content_sha256: str) -> tuple[PendingCreate, bool]:
        role, day = self._key(target)
        self._validate(scope_sha256, content_sha256)
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT scope, content, nonce FROM pending "
                                   "WHERE role=? AND day=?", (role, day)).fetchone()
                if row:
                    conn.execute("COMMIT")
                    return self._record(row), False
                intent = PendingCreate(scope_sha256, content_sha256, secrets.token_hex(32))
                conn.execute("INSERT INTO pending VALUES (?, ?, ?, ?, ?)",
                             (role, day, intent.scope_sha256, intent.content_sha256, intent.nonce))
                conn.execute("COMMIT")
                return intent, True
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None

    def verified(self, target: PeriodicTarget | RecurringTarget, intent: PendingCreate) -> None:
        role, day = self._key(target)
        if not isinstance(intent, PendingCreate):
            raise PeriodicNoteError("invalid_periodic_intent")
        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                deleted = conn.execute(
                    "DELETE FROM pending WHERE role=? AND day=? AND scope=? AND content=? AND nonce=?",
                    (role, day, intent.scope_sha256, intent.content_sha256, intent.nonce),
                )
                if deleted.rowcount != 1:
                    raise PeriodicNoteError("periodic_intent_changed")
                conn.execute("COMMIT")
        except PeriodicNoteError:
            raise
        except Exception:
            raise PeriodicNoteError("periodic_intent_state_unavailable") from None
