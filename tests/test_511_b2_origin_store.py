import sqlite3

import pytest

from obsidian_automation.b2_publication_origin import (
    B2Origin, OriginUnavailable, read_origin, record_origin,
)


RUN = "1" * 32
SHA = "a" * 40
GEN = "b" * 64
ENDPOINT = "c" * 64


def database(path):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE runs (run_id TEXT PRIMARY KEY, trigger TEXT, status TEXT,
          created REAL, completed REAL, stage TEXT, remote_ref TEXT);
        CREATE TABLE settings (id INTEGER PRIMARY KEY, source_name TEXT,
          destination_name TEXT);
        CREATE TABLE connection_write (id INTEGER PRIMARY KEY, verified INTEGER);
        CREATE TABLE connection_binding (id INTEGER PRIMARY KEY, generation TEXT);
        INSERT INTO settings VALUES (1,'nextcloud','gitea');
        INSERT INTO connection_write VALUES (1,1);
    """)
    db.execute("INSERT INTO connection_binding VALUES (1,?)",(GEN,))
    db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
               (RUN, "manual", "saved", 1.0, 2.0, "verify", SHA))
    return db


def test_insert_only_origin_and_pinned_read(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    db = database(state / "snapshot.sqlite3")
    origin = B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT)
    with db:
        record_origin(db, origin)
    db.close()
    assert read_origin(state, run_id=RUN, repository_id=7,
                       endpoint_sha256=ENDPOINT) == origin
    with sqlite3.connect(state / "snapshot.sqlite3") as changed:
        changed.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                        ("2" * 32, "manual", "failed", 3.0, 4.0, "verify", SHA))
    with pytest.raises(OriginUnavailable):
        read_origin(state, run_id=RUN, repository_id=7,
                    endpoint_sha256=ENDPOINT)
    assert read_origin(state, run_id=RUN, repository_id=7,
                       endpoint_sha256=ENDPOINT, current=False) == origin


@pytest.mark.parametrize("field,value", [
    ("status", "failed"), ("stage", "push"), ("trigger", "unknown"),
    ("completed", 0.0), ("created", float("inf")), ("remote_ref", "0" * 40),
])
def test_rejects_invalid_run_proof(tmp_path, field, value):
    db = database(tmp_path / "snapshot.sqlite3")
    db.execute(f"UPDATE runs SET {field}=?", (value,))
    origin = B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT)
    with db:
        with pytest.raises(OriginUnavailable):
            record_origin(db, origin)
    assert db.execute("SELECT name FROM sqlite_master WHERE name='publisher_origins_v1'").fetchone() is None
    db.close()


def test_requires_transaction_and_never_replaces_binding(tmp_path):
    db = database(tmp_path / "snapshot.sqlite3")
    first = B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT)
    db.commit()
    with pytest.raises(OriginUnavailable):
        record_origin(db, first)
    with db:
        db.execute("BEGIN")
        record_origin(db, first)
    replay = B2Origin(RUN, "saved", SHA, GEN, 8, ENDPOINT)
    with db:
        db.execute("BEGIN")
        with pytest.raises(OriginUnavailable):
            record_origin(db, replay)
    assert db.execute("SELECT repository_id FROM publisher_origins_v1").fetchone() == (7,)
    db.close()


def test_rollback_leaves_no_origin(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    db = database(state / "snapshot.sqlite3")
    try:
        with db:
            record_origin(db, B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT))
            raise RuntimeError("abort")
    except RuntimeError:
        pass
    db.close()
    with pytest.raises(OriginUnavailable):
        read_origin(state, run_id=RUN, repository_id=7,
                    endpoint_sha256=ENDPOINT, current=False)


def test_later_admission_with_earlier_clock_neither_run_is_current(tmp_path):
    state = tmp_path/"private"
    state.mkdir(mode=0o700)
    db = database(state/"snapshot.sqlite3")
    with db:
        record_origin(db, B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT))
    with db:
        db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                   ("2"*32, "manual", "no_changes", 0.0, 0.5, "verify", SHA))
        record_origin(db, B2Origin("2"*32, "no_changes", SHA, GEN, 7, ENDPOINT))
    db.close()
    for run in (RUN, "2"*32):
        with pytest.raises(OriginUnavailable):
            read_origin(state, run_id=run, repository_id=7, endpoint_sha256=ENDPOINT)
        assert read_origin(state, run_id=run, repository_id=7, endpoint_sha256=ENDPOINT, current=False).run_id == run


@pytest.mark.parametrize("repository,endpoint", [(8, ENDPOINT), (7, "d" * 64)])
def test_reader_enforces_pins(tmp_path, repository, endpoint):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    db = database(state / "snapshot.sqlite3")
    with db:
        record_origin(db, B2Origin(RUN, "saved", SHA, GEN, 7, ENDPOINT))
    db.close()
    with pytest.raises(OriginUnavailable):
        read_origin(state, run_id=RUN, repository_id=repository,
                    endpoint_sha256=endpoint, current=False)
