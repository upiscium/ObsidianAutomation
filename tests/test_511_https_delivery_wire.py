"""Real HTTPS receive-pack in a detached loopback-only namespace, never GitHub."""
import base64
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from fixture_511_https_preview import RID, enrolled
from fixture_511_https_receiver import smart_core
from test_local_publication_delivery import fixture, git
from test_511_https_source_wire import controls
from obsidian_automation import b2_publication as handoff
from obsidian_automation import local_publication_preview as lp
from obsidian_automation import publication_https_delivery as send
from obsidian_automation.publication_https_source import ReaderAccess

_PUBLIC_ENV = lp._git_env
pytestmark = pytest.mark.skipif(os.environ.get("OA511_SEND_LAB") != "1",
                               reason="requires sealed HTTPS send lab with loopback github.com:443")


@pytest.fixture
def sender(enrolled, tmp_path, monkeypatch):
    e = enrolled
    with smart_core(tmp_path, e["core"]) as receiver:
        writer = tmp_path/"public-writer-only"
        writer.mkdir(mode=0o700)
        profile = writer/"github-write.json"
        profile.write_text(json.dumps(dict(version=1, endpoint=receiver.url, ref="refs/heads/main",
                                          username=receiver.username, token=receiver.token)))
        profile.chmod(0o600)
        # Unlike the prior reader-only test, NO public URL rewrite/file fallback.
        def public_env(home, *, fixture):
            env = _PUBLIC_ENV(home, fixture=fixture)
            env["GIT_SSL_CAINFO"] = str(receiver.ca_file)
            env["PATH"] = "/usr/bin:/bin"
            return env
        monkeypatch.setattr(lp, "_git_env", public_env)
        controls(e, monkeypatch)
        # Both actual Node entrypoints must fail closed if ANY write enrollment
        # metadata, token, inherited FD, or profile is visible.
        js = '''
assert.equal(fs.existsSync(%s),false);
for(const k of ["OA511_WRITE_DIR","OA511_WRITE_FINGERPRINT"]) assert.equal(process.env[k],undefined);
for(const v of [...Object.values(process.env),...process.argv]) assert.notEqual(createHash("sha256").update(v).digest("hex"),%s);
for(const fd of fs.readdirSync("/proc/self/fd")){
 let p;try{p=fs.readlinkSync("/proc/self/fd/"+fd)}catch(e){if(e.code==="ENOENT")continue;throw e}
 assert.notEqual(p,%s);
}
''' % (json.dumps(str(profile)), json.dumps(sha256(receiver.token.encode()).hexdigest()), json.dumps(str(profile)))
        for name in ("validate-repo.mjs", "test/smoke.test.mjs"):
            path = e["core_work"]/"98-System/99-dev"/name
            path.write_text(path.read_text()+js)
        git(e["core_work"], "add", ".")
        git(e["core_work"], "commit", "-qm", "Writer isolation canaries")
        git(e["core_work"], "push", "-q", "origin", "HEAD:main")
        access = ReaderAccess(e["reader"], Path(e["server"].ca_file))
        config = send.HttpsDeliveryConfig(e["config"], e["b2"], e["run"], RID, access,
                                         send.WriterAccess(writer, receiver.ca_file), enabled=True)
        e.update(receiver=receiver, writer_profile=profile, send_config=config)
        yield e


def prepare(e):
    c = e["send_config"]
    with e["writer_profile"].open("rb") as fd:
        os.set_inheritable(fd.fileno(), True)
        return handoff.prepare_b2_preview(c.b2_state, c.preview, run_id=c.run_id,
                                         repository_id=RID, reader=c.reader)


def state(e, run=None):
    return handoff.publication_state(e["b2"], e["state"], run_id=run or e["run"],
                                    repository_id=RID, endpoint_sha256=e["endpoint"])


def test_https_acceptance_and_anonymous_readback_are_same_run(sender, monkeypatch):
    e = sender
    bound = prepare(e)
    receiver = e["receiver"]
    receiver.events.clear()
    actual = lp._git
    calls = []
    def observe(args, *, cwd, env, **kw):
        calls.append((args[0], "OA511_WRITE_DIR" in env))
        if "OA511_WRITE_DIR" in env:
            assert args[0] == "push" and cwd.name == "send.git"
            assert not (cwd/".git").exists()  # new bare store, not a checkout
            assert env["GIT_ALLOW_PROTOCOL"] == "https"
            assert receiver.token not in json.dumps(env) and receiver.token not in json.dumps(args)
        return actual(args, cwd=cwd, env=env, **kw)
    monkeypatch.setattr(lp, "_git", observe)
    result = send.deliver_https(e["send_config"])
    assert result.status == "published_verified" and result.attributed_update
    assert receiver.updates == [(bound.core_before_sha, bound.candidate_sha, "refs/heads/main")]
    assert state(e) == "https_verified_update"
    assert [op for op, writer in calls if writer] == ["push"]
    events = receiver.events.copy()
    assert any(x == dict(kind="receive", method="POST", auth="writer") for x in events)
    assert any(x == dict(kind="fetch", method="POST", auth="none") for x in events)
    assert not any(x["auth"] == "unexpected" for x in events)
    before = len(calls)
    assert send.deliver_https(e["send_config"]).status == "already_published_verified"
    assert len(calls) == before and receiver.events == events
    for path in e["state"].rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            for secret in (receiver.token, e["server"].token, e["server"].writer_token):
                assert secret.encode() not in content
            assert base64.b64encode((receiver.username+":"+receiver.token).encode()) not in content
    print("HTTPS_SEND_TRACE", json.dumps(dict(accepted_updates=len(receiver.updates),
          transport="real_tls_receive_pack", independent_read="anonymous_new_clone",
          same_run=True, isolated_node_checks=2, secret_in_state=False, resend_requests=0, events=events)))


@pytest.mark.parametrize("fault", ["reject_writes", "lose_ack", "fail_reads_after_receive"])
def test_uncertain_or_refused_send_never_retries(sender, fault):
    e = sender
    bound = prepare(e)
    receiver = e["receiver"]
    setattr(receiver, fault, True)
    result = send.deliver_https(e["send_config"])
    assert result.status == "unknown" and not result.attributed_update
    expected_updates = 0 if fault == "reject_writes" else 1
    assert len(receiver.updates) == expected_updates
    assert git(e["core"], "rev-parse", "main") == (
        bound.core_before_sha if fault == "reject_writes" else bound.candidate_sha)
    assert state(e) == "unconfirmed"
    events = receiver.events.copy()
    setattr(receiver, fault, False)
    assert send.deliver_https(e["send_config"]).status == "unknown"
    assert receiver.events == events
    print("HTTPS_SEND_REFUSAL", json.dumps(dict(case=fault, updates=expected_updates,
                                              status="unknown", resend_requests=0)))


def test_same_plan_two_runs_cannot_share_success(sender):
    e = sender
    a = prepare(e)
    e["receiver"].reject_writes = True
    assert send.deliver_https(e["send_config"]).status == "unknown"
    run_a = e["run"]
    e["run"] = e["submit"]()
    e["send_config"] = replace(e["send_config"], run_id=e["run"])
    b = prepare(e)
    assert (a.run_key, a.candidate_sha) == (b.run_key, b.candidate_sha)
    e["receiver"].reject_writes = False
    assert send.deliver_https(e["send_config"]).status == "published_verified"
    assert len(e["receiver"].updates) == 1
    assert state(e, run_a) == "unconfirmed" and state(e) == "https_verified_update"
    assert (e["state"]/"deliveries"/run_a/"result.json").read_text() != (
        e["state"]/"deliveries"/e["run"]/"result.json").read_text()
    # Even an exact copied success must not transfer delivery authority.
    (e["state"]/"deliveries"/run_a/"result.json").write_bytes(
        (e["state"]/"deliveries"/e["run"]/"result.json").read_bytes())
    assert state(e, run_a) == "unconfirmed"
    print("HTTPS_TWO_RUNS", json.dumps(dict(same_source=True, same_plan=True, same_candidate=True,
          first="unconfirmed", second="https_verified_update", updates=1, copied_result="unconfirmed")))


@pytest.mark.parametrize("timing", ["before_admission", "at_push"])
def test_matching_ref_from_another_actor_is_not_send_success(sender, monkeypatch, timing):
    e = sender
    bound = prepare(e)
    core = e["state"]/"runs"/bound.run_key/"core"
    def other():
        # Another synthetic actor, not the HTTPS sender. This is fixture setup.
        git(core, "push", "-q", e["core"].as_uri(), bound.candidate_sha+":refs/heads/main")
    if timing == "before_admission":
        other()
    else:
        actual = lp._git
        def race(args, **kw):
            if args[0] == "push":
                other()
            return actual(args, **kw)
        monkeypatch.setattr(lp, "_git", race)
    result = send.deliver_https(e["send_config"])
    assert result.status == ("blocked_conflict" if timing == "before_admission" else "unknown")
    assert not result.attributed_update and state(e) == "unconfirmed"
    assert not e["receiver"].updates  # no update from the HTTPS POST
    assert git(e["core"], "rev-parse", "main") == bound.candidate_sha


def test_readback_of_a_later_ref_cannot_confirm_accepted_send(sender, monkeypatch):
    e = sender
    bound = prepare(e)
    actual = lp._git
    advanced = []
    def move(args, **kw):
        if args[0] == "clone":
            assert e["receiver"].updates == [(bound.core_before_sha, bound.candidate_sha, "refs/heads/main")]
            tree = git(e["core"], "rev-parse", bound.candidate_sha+"^{tree}")
            later = git(e["core"], "-c", "user.name=Fixture", "-c", "user.email=qa@example.invalid",
                        "commit-tree", tree, "-p", bound.candidate_sha, "-m", "Another publication")
            git(e["core"], "update-ref", "refs/heads/main", later, bound.candidate_sha)
            advanced.append(later)
        return actual(args, **kw)
    monkeypatch.setattr(lp, "_git", move)
    assert send.deliver_https(e["send_config"]).status == "unknown"
    assert len(advanced) == 1 and state(e) == "unconfirmed"


@pytest.mark.parametrize("fault", ["stale_b2", "rotated_writer", "invalid_ca", "disabled"])
def test_admission_refusal_has_no_public_push(sender, monkeypatch, fault):
    e = sender
    prepare(e)
    cfg = e["send_config"]
    if fault == "stale_b2":
        e["submit"]()
    elif fault == "invalid_ca":
        cfg = replace(cfg, writer=replace(cfg.writer, ca_file=cfg.reader.ca_file))
    elif fault == "disabled":
        cfg = replace(cfg, enabled=False)
    else:
        actual = lp._git
        def rotate(args, **kw):
            if args[0] == "init":
                with e["writer_profile"].open("ab") as f:
                    f.write(b"\n")
            return actual(args, **kw)
        monkeypatch.setattr(lp, "_git", rotate)
    e["receiver"].events.clear()
    if fault == "invalid_ca":
        assert send.deliver_https(cfg).status == "unknown"
    else:
        with pytest.raises((ValueError, lp.PreviewError)):
            send.deliver_https(cfg)
    assert not any(x["kind"].startswith("receive") for x in e["receiver"].events)
    assert not e["receiver"].updates


def test_noop_is_not_a_public_update(sender):
    from obsidian_automation.public_publish import PROJECTION_COMMIT_SUBJECT
    e = sender
    (e["core_work"]/"98-System/view.js").write_text("new\n")
    git(e["core_work"], "add", ".")
    git(e["core_work"], "commit", "-qm", PROJECTION_COMMIT_SUBJECT)
    git(e["core_work"], "push", "-q", "origin", "HEAD:main")
    bound = prepare(e)
    assert bound.candidate_sha is None
    result = send.deliver_https(e["send_config"])
    assert result.status == "no_changes_verified" and not result.attributed_update
    assert state(e) == "https_verified_no_change" and not e["receiver"].updates
    assert not any(x["kind"].startswith("receive") for x in e["receiver"].events)


def test_pending_intent_consumes_attempt_and_inspection_has_no_io(sender, monkeypatch):
    e = sender
    bound = prepare(e)
    folder = e["state"]/"deliveries"/e["run"]
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    handoff._store_once(folder/"intent.json", {**handoff.https_delivery_fields(bound), "status": "started"})
    monkeypatch.setattr(lp, "_git", lambda *a, **kw: pytest.fail("no Git on pending/reload"))
    before = [(p, p.read_bytes()) for p in e["state"].rglob("*.json")]
    assert send.deliver_https(e["send_config"]).status == "unknown"
    for _ in range(2):
        assert state(e) == "unconfirmed"
    assert all(p.read_bytes() == data for p, data in before)
    assert not (folder/"result.json").exists()
