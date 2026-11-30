"""Read-only observation of private periodic-create intents."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import os
from pathlib import Path
import sqlite3
import stat

from .periodic_notes import PeriodicNoteError

_DB = "periodic-create.sqlite3"
_UNAVAILABLE = "preview_intent_state_unavailable"


@dataclass(frozen=True)
class PendingPreviewState:
    create_pending: bool
    posting_pending: bool
    generation: tuple[int, int, int, int, int] | None = field(repr=False)


@dataclass(frozen=True)
class RecurringPendingPreviewState:
    recurring_pending: bool
    generation: tuple[int, int, int, int, int] | None = field(repr=False)


def _unavailable():
    raise PeriodicNoteError(_UNAVAILABLE)


def _directory(state: Path):
    info = state.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or state.resolve(strict=True) != state):
        _unavailable()


def _sidecars(state: Path):
    # Permit neither recovery nor a stale base-file view. Check only fixed names.
    for suffix in ("-journal", "-shm", "-wal"):
        try:
            (state / (_DB + suffix)).lstat()
        except FileNotFoundError:
            continue
        _unavailable()


def _identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
        _unavailable()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _observe(state: Path, inspect, absent):
    """Both previews read the same optional DB; never open it through a journal writer."""
    try:
        state = Path(state).absolute()
        _directory(state)
        path = state / _DB
        _sidecars(state)
        try:
            info = path.lstat()
        except FileNotFoundError:
            _sidecars(state)
            return absent, None
        generation = _identity(info)
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            header = os.pread(fd, 20, 0)
            if (_identity(os.fstat(fd)) != generation or len(header) != 20 or header[:16] != b"SQLite format 3\0"
                    or header[18:20] != b"\x01\x01"):
                _unavailable()  # a WAL file can appear to use "delete" when opened immutable
        finally:
            os.close(fd)
        # as_uri safely quotes path characters; immutable prevents SQLite
        # recovery and mode=ro prevents any write-capable connection.
        uri = path.as_uri() + "?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA query_only=ON")
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 128 * 1024)
            conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 32)
            budget = iter(range(200))
            conn.set_progress_handler(lambda: next(budget, None) is None, 100)
            if conn.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                _unavailable()
            objects = {name: kind == "table" and page > 0 for name, kind, page in conn.execute(
                "SELECT name,type,rootpage FROM sqlite_schema WHERE name IN ('pending','subscription_pending')")}
            if not objects.get("pending"):
                _unavailable()
            schema = conn.execute("PRAGMA table_info(pending)").fetchall()
            if [(r[1], r[2].upper(), r[3], r[5]) for r in schema] != [
                ("role", "TEXT", 1, 1), ("day", "TEXT", 1, 2),
                ("scope", "TEXT", 1, 0), ("content", "TEXT", 1, 0), ("nonce", "TEXT", 1, 0)
            ]:
                _unavailable()
            found = inspect(conn, objects)
        finally:
            conn.close()
        _directory(state)
        _sidecars(state)
        if _identity(path.lstat()) != generation:
            _unavailable()
        return found, generation
    except PeriodicNoteError:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError, OverflowError):
        raise PeriodicNoteError(_UNAVAILABLE) from None


def _current_pending(state: Path, day: date, *, daily: bool) -> PendingPreviewState:
    if type(day) is not date or day.year < 100:
        _unavailable()

    def inspect(conn, objects):
        create = conn.execute("SELECT 1 FROM pending WHERE role='monthly' AND day=? LIMIT 1",
                              (day.replace(day=1).isoformat(),)).fetchone() is not None
        if daily and not create:
            create = conn.execute("SELECT 1 FROM pending WHERE role='daily' AND day=? LIMIT 1",
                                  (day.isoformat(),)).fetchone() is not None
        posting = False
        if "subscription_pending" in objects:
            if not objects["subscription_pending"]:
                _unavailable()
            schema = conn.execute("PRAGMA table_info(subscription_pending)")
            if [(r[1], r[2].upper(), r[3], r[5]) for r in schema] != [
                ("month", "TEXT", 0, 1), ("scope", "TEXT", 1, 0), ("before_hash", "TEXT", 1, 0),
                ("content", "TEXT", 1, 0), ("entries", "TEXT", 1, 0), ("nonce", "TEXT", 1, 0)
            ]:
                _unavailable()
            posting = conn.execute("SELECT 1 FROM subscription_pending WHERE month=? LIMIT 1",
                                   (day.isoformat()[:7],)).fetchone() is not None
        return create, posting
    pair, generation = _observe(state, inspect, (False, False))
    return PendingPreviewState(*pair, generation)


def observe_periodic_pending(state: Path, day: date) -> PendingPreviewState:
    return _current_pending(state, day, daily=True)


def observe_subscription_pending(state: Path, day: date) -> PendingPreviewState:
    """A previous-month append or unrelated Daily is not the current Monthly's intent."""
    return _current_pending(state, day, daily=False)


def observe_recurring_pending(state: Path) -> RecurringPendingPreviewState:
    """The real batch first considers ALL recurring intents, including previous dates."""
    def inspect(conn, _):
        return conn.execute("SELECT 1 FROM pending WHERE role GLOB 'recurring:*' LIMIT 1").fetchone() is not None
    return RecurringPendingPreviewState(*_observe(state, inspect, False))
