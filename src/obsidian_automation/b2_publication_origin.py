"""Private, insert-only provenance for authenticated B2 publication observations."""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import sqlite3
import stat


class OriginUnavailable(ValueError):
    """An origin cannot safely be admitted or read."""


@dataclass(frozen=True, slots=True, repr=False)
class B2Origin:
    run_id: str
    status: str
    source_sha: str
    generation: str
    repository_id: int
    endpoint_sha256: str


_HEX = re.compile(r"[a-f0-9]{64}\Z")
_SOURCE = re.compile(r"[a-f0-9]{40}\Z")
_RUN = re.compile(r"[a-f0-9]{32}\Z")


def _valid_origin(origin: B2Origin) -> bool:
    return (
        type(origin) is B2Origin
        and isinstance(origin.run_id, str) and _RUN.fullmatch(origin.run_id) is not None
        and origin.status in ("saved", "no_changes")
        and isinstance(origin.source_sha, str) and _SOURCE.fullmatch(origin.source_sha) is not None
        and any(c != "0" for c in origin.source_sha)
        and isinstance(origin.generation, str) and _HEX.fullmatch(origin.generation) is not None
        and type(origin.repository_id) is int and 0 < origin.repository_id < 2**63
        and isinstance(origin.endpoint_sha256, str)
        and re.fullmatch(r"[a-f0-9]{64}", origin.endpoint_sha256) is not None
    )


def _proof(db: sqlite3.Connection, origin: B2Origin, *, live: bool = True) -> bool:
    row = db.execute(
        "SELECT status,stage,remote_ref,trigger,created,completed FROM runs WHERE run_id=?", (origin.run_id,)
    ).fetchone()
    if row is None:
        return False
    status, stage, sha, trigger, created, completed = row
    if not (status == origin.status and stage == "verify" and sha == origin.source_sha
            and trigger in ("manual", "scheduled") and all(type(v) in (int, float) and math.isfinite(v)
            for v in (created, completed)) and 0 <= created <= completed):
        return False
    return not live or db.execute(
        """SELECT s.source_name,s.destination_name,w.verified,b.generation
             FROM settings s, connection_write w, connection_binding b
            WHERE s.id=1 AND w.id=1 AND b.id=1"""
    ).fetchone() == ("nextcloud", "gitea", 1, origin.generation)


def record_origin(db: sqlite3.Connection, origin: B2Origin) -> None:
    if not db.in_transaction or not _valid_origin(origin) or not _proof(db, origin):
        raise OriginUnavailable("origin unavailable")
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS publisher_origins_v1 (
            run_id TEXT PRIMARY KEY, status TEXT NOT NULL, source_sha TEXT NOT NULL,
            generation TEXT NOT NULL, repository_id INTEGER NOT NULL,
            endpoint_sha256 TEXT NOT NULL)""")
        db.execute("INSERT INTO publisher_origins_v1 VALUES (?,?,?,?,?,?)",
                   (origin.run_id, origin.status, origin.source_sha, origin.generation,
                    origin.repository_id, origin.endpoint_sha256))
    except sqlite3.Error:
        raise OriginUnavailable("origin unavailable") from None


def read_origin(state: Path, *, run_id: str, repository_id: int,
                endpoint_sha256: str, current: bool = True) -> B2Origin:
    if (not isinstance(run_id, str) or _RUN.fullmatch(run_id) is None
            or type(current) is not bool
            or type(repository_id) is not int or not 0 < repository_id < 2**63
            or not isinstance(endpoint_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", endpoint_sha256) is None):
        raise OriginUnavailable("origin unavailable")
    try:
        state = Path(state)
        ds = os.lstat(state)
        if (not stat.S_ISDIR(ds.st_mode) or stat.S_ISLNK(ds.st_mode)
                or ds.st_uid != os.geteuid() or ds.st_mode & 0o077):
            raise OriginUnavailable("origin unavailable")
        path = state / "snapshot.sqlite3"
        fs = os.lstat(path)
        if (not stat.S_ISREG(fs.st_mode) or fs.st_uid != os.geteuid()
                or fs.st_nlink != 1 or fs.st_mode & 0o022):
            raise OriginUnavailable("origin unavailable")
        db = sqlite3.connect(path.absolute().as_uri()+"?mode=ro", uri=True, timeout=2)
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            row = db.execute("""SELECT run_id,status,source_sha,generation,repository_id,endpoint_sha256
                                  FROM publisher_origins_v1 WHERE run_id=?""", (run_id,)).fetchone()
            if row is None:
                raise OriginUnavailable("origin unavailable")
            origin = B2Origin(*row)
            if (not _valid_origin(origin) or origin.repository_id != repository_id
                    or origin.endpoint_sha256 != endpoint_sha256
                    or not _proof(db, origin, live=current)):
                raise OriginUnavailable("origin unavailable")
            if current:
                latest = db.execute("SELECT run_id FROM runs ORDER BY created DESC,rowid DESC LIMIT 1").fetchone()
                admitted = db.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
                if latest != (run_id,) or admitted != latest:
                    raise OriginUnavailable("origin unavailable")
            return origin
        finally:
            db.close()
    except OriginUnavailable:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        raise OriginUnavailable("origin unavailable") from None
