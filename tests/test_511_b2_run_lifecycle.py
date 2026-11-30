import hashlib
import threading
import uuid

import pytest

from obsidian_automation import snapshot_app, snapshot_setup
from obsidian_automation.b2_publication_origin import B2Origin, OriginUnavailable, read_origin
from obsidian_automation.snapshot_job import SnapshotJob
from test_snapshot_setup import sample
from test_511_snapshot_origin import _setup


SHA = "a" * 40
REPO = 123


class Adapter:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, run_id):
        self.calls.append(run_id)
        return self.result


def test_provenance_off_does_not_probe_or_publish(tmp_path, monkeypatch):
    connections = sample()
    connections.update(git_url="https://git.invalid/gitea/upiscium/ObsidianVault.git",
                       branch="main")
    adapter = Adapter(("saved", "verify", SHA))
    monkeypatch.setattr(snapshot_app, "SnapshotAdapter", lambda *a, **k: adapter)
    monkeypatch.setattr(snapshot_setup, "observe_publisher_origin",
                        lambda *a, **k: pytest.fail("optional probe must stay off"))
    runner = snapshot_app.make_snapshot_runner(None, connections)
    assert runner("1" * 32) == ("saved", "verify", SHA)
    assert adapter.calls == ["1" * 32]


def _setup_runner(tmp_path, monkeypatch, result=("saved", "verify", SHA),
                  observations=None):
    store, generation, value = _setup(tmp_path, monkeypatch)
    adapter = Adapter(result)
    monkeypatch.setattr(snapshot_app, "SnapshotAdapter", lambda *a, **k: adapter)
    seen = []
    responses = iter(observations if observations is not None else
                     [hashlib.sha256(value["git_url"].encode()).hexdigest()] * 2)

    def observe(_store, **kwargs):
        seen.append(kwargs)
        return next(responses)

    monkeypatch.setattr(snapshot_setup, "observe_publisher_origin", observe)
    # make_snapshot_runner imports observer at call time
    runner = snapshot_app.make_snapshot_runner(store, None, repository_id=REPO,
                                              endpoint_sha256=hashlib.sha256(value["git_url"].encode()).hexdigest())
    return store, generation, runner, adapter, seen


@pytest.mark.parametrize("observations,result", [
    ([None, None], ("saved", "verify", SHA)),
    (["b" * 64, "b" * 64], ("saved", "verify", SHA)),
    (["a" * 64, None], ("saved", "verify", SHA)),
    (["a" * 64, "a" * 64], ("failed", "verify", SHA)),
    (["a" * 64, "a" * 64], ("saved", "push", SHA)),
])
def test_unverified_b2_does_not_return_proof(tmp_path, monkeypatch, observations, result):
    store, _, runner, _, _ = _setup_runner(tmp_path, monkeypatch, result, observations)
    assert type(runner("1" * 32)) is tuple


def test_callback_receives_generated_run_id_and_origin_replay_never_backfills(tmp_path, monkeypatch):
    store, generation, runner, adapter, seen = _setup_runner(tmp_path, monkeypatch)
    request_id = uuid.uuid4().hex
    job = SnapshotJob(tmp_path / "job", runner, connection_generation=generation)
    try:
        kind, receipt = job.submit(request_id)
        job._worker.join(3)
        run_id = receipt["run_id"]
        assert kind == "accepted" and run_id != request_id
        assert adapter.calls == [run_id]
        assert seen[0]["generation"] == generation
        endpoint = hashlib.sha256(store.connections().git_remote.encode()).hexdigest()
        assert read_origin(job.state, run_id=run_id, repository_id=REPO,
                           endpoint_sha256=endpoint).run_id == run_id
        assert job.submit(request_id)[0] == "replayed"
        assert len(adapter.calls) == 1
    finally:
        job.close()


def test_restart_does_not_backfill_existing_success(tmp_path, monkeypatch):
    store, generation, runner, adapter, _ = _setup_runner(tmp_path, monkeypatch)
    job = SnapshotJob(tmp_path / "job", adapter, connection_generation=generation)  # old, unbound run
    _, receipt = job.submit(uuid.uuid4().hex)
    job._worker.join(3)
    run_id = receipt["run_id"]
    job.close()
    restarted = SnapshotJob(tmp_path / "job", runner, connection_generation=generation)
    try:
        assert restarted.run(run_id)["status"] == "saved"
        assert adapter.calls == [run_id]
        with pytest.raises(OriginUnavailable):
            read_origin(restarted.state, run_id=run_id, repository_id=REPO,
                        endpoint_sha256=hashlib.sha256(store.connections().git_remote.encode()).hexdigest())
    finally:
        restarted.close()


def test_connection_rotation_during_runner_does_not_bind_old_proof(tmp_path, monkeypatch):
    store, generation, _, _, _ = _setup_runner(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    origin = B2Origin("1" * 32, "saved", SHA, generation, REPO, "a" * 64)

    def runner(run_id):
        entered.set()
        assert release.wait(3)
        return B2Origin(run_id, origin.status, origin.source_sha, origin.generation,
                        origin.repository_id, origin.endpoint_sha256)

    job = SnapshotJob(tmp_path / "job", runner, connection_generation=generation)
    try:
        _, receipt = job.submit(uuid.uuid4().hex)
        assert entered.wait(3)
        job.connections_saved("2" * 64)
        release.set()
        job._worker.join(3)
        with pytest.raises(OriginUnavailable):
            read_origin(job.state, run_id=receipt["run_id"], repository_id=REPO,
                        endpoint_sha256="a" * 64, current=False)
    finally:
        release.set()
        job.close()


def test_wrong_run_origin_is_unconfirmed_without_proof(tmp_path):
    state = tmp_path / "job"
    job = SnapshotJob(state, lambda _: B2Origin("f" * 32, "saved", SHA,
                                                "b" * 32, REPO, "c" * 64))
    try:
        _, receipt = job.submit(uuid.uuid4().hex)
        job._worker.join(3)
        assert job.run(receipt["run_id"])["status"] == "unconfirmed"
        assert job.db.execute("SELECT name FROM sqlite_master WHERE name='publisher_origins_v1'").fetchone() is None
    finally:
        job.close()


def test_proof_capture_failure_does_not_leave_the_job_running(tmp_path):
    calls=[]
    def malformed(run):
        return B2Origin(run,"saved",SHA,"b"*64,7,"invalid")
    job=SnapshotJob(tmp_path/"state",malformed,connection_generation="b"*64,origin_sink=calls.append)
    try:
        _,r=job.submit(uuid.uuid4().hex)
        job._worker.join(3)
        assert job.run(r["run_id"])["status"]=="unconfirmed"
        assert job.settings()["gitea_write"]=="unverified" and calls==[]
        assert job.db.execute("SELECT 1 FROM sqlite_master WHERE name='publisher_origins_v1'").fetchone() is None
    finally:
        job.close()


def test_lost_postcommit_notification_is_recoverable_only_by_that_id(tmp_path):
    state,inbox=tmp_path/"b2",tmp_path/"publisher"
    inbox.mkdir(mode=0o700)
    run_calls=[]; notifications=[]
    def capture(run):
        run_calls.append(run)
        return B2Origin(run,"saved",SHA,"c"*64,REPO,"d"*64)
    def interrupted(run):
        # Independent reader can already see BOTH committed rows at notification.
        assert read_origin(state,run_id=run,repository_id=REPO,endpoint_sha256="d"*64).run_id==run
        notifications.append(run)
        raise OSError("synthetic unavailable inbox")
    req=uuid.uuid4().hex
    job=SnapshotJob(state,capture,connection_generation="c"*64,origin_sink=interrupted)
    try:
        _,row=job.submit(req)
        job._worker.join(3)
        run=row["run_id"]
        assert run_calls==notifications==[run] and job.run(run)["status"]=="saved"
        assert job.submit(req)[0]=="replayed" and notifications==[run] and not list(inbox.iterdir())
    finally:
        job.close()
    from obsidian_automation.b2_publication import receive_run,publication_state
    pins=dict(repository_id=REPO,endpoint_sha256="d"*64)
    with pytest.raises(OriginUnavailable):
        receive_run(state,inbox,run_id=req,**pins)
    receive_run(state,inbox,run_id=run,**pins)
    assert publication_state(state,inbox,run_id=run,**pins)=="source_received"
    assert run_calls==notifications==[run] and not (inbox/"deliveries").exists()


def test_next_admission_cannot_overtake_committed_notification(tmp_path):
    state,inbox=tmp_path/"b2",tmp_path/"pub"
    inbox.mkdir(mode=0o700)
    hook=snapshot_app.make_origin_sink(state,inbox,REPO,"d"*64)
    observed=[]
    def receive(run):
        # Another thread attempts the *same* lock submit uses, without sleeping.
        busy=[]
        def probe():
            acquired=job._lock.acquire(blocking=False)
            busy.append(not acquired)
            if acquired:
                job._lock.release()
        t=threading.Thread(target=probe)
        t.start()
        t.join(2)
        hook(run)  # an independent SQLite read already sees the completion
        observed.append((run,busy))
    job=SnapshotJob(state,lambda r:B2Origin(r,"saved",SHA,"c"*64,REPO,"d"*64),
                    connection_generation="c"*64,origin_sink=receive)
    try:
        expected=[]
        for _ in range(2):
            _,r=job.submit(uuid.uuid4().hex)
            job._worker.join(3)
            expected.append((r["run_id"],[True]))
        assert observed==expected
        assert all((inbox/"b2-handoffs"/r/"source.json").is_file() for r,_ in expected)
    finally:
        job.close()
