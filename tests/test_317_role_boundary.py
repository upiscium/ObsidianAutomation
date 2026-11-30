"""Real roles and fixed handoff names; *only* the guarded, rootless tmpfs fixture may opt in."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import subprocess
from urllib.parse import urlsplit

import pytest

from fixture_317_roles import (
    CONFIG, LAB, NAMES, OTHER, POLICY, PRINCIPAL, PROMOTER, REPO, STATE, STATUS, TOKEN, WEB,
    as_role, before_live, guard_namespace, provision,
)
from fixture_317_uid_dav import promotion_dav
from obsidian_automation import core_audit_status_file as slots
from obsidian_automation.core_audit_observation import POLICY_MISMATCH_REASON
from obsidian_automation.core_ordered_observation import CONFLICT_REASON
from obsidian_automation.core_promotion_transport import load_checkpoint
from test_317_ordered_witness import REL
from test_promotion_deployment import _commit, _git, _policy

pytestmark = pytest.mark.skipif(os.environ.get("OA317_DISPOSABLE_UIDS") != "1",
                                reason="requires dedicated rootless #317 NSS/ACL fixture; never run roles on host")
FILES = (STATUS/slots._LEAF, STATUS/slots._ORDERED_LEAF, STATUS/slots._CONFLICT_LEAF)
HUMAN = b"fixture manual revision, different from both commits\n"
DESIRED = b"const version = 3;\n"


def sha(body):
    return hashlib.sha256(body).hexdigest()


def identity(path):
    s = path.stat()
    return (s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_gid,s.st_nlink,s.st_size,s.st_mtime_ns,s.st_ctime_ns,
            sha(path.read_bytes()))


def snapshot(paths):
    return {str(p):identity(p) for p in paths}


def named_reader(path, *, directory=False, default=False):
    # Linux encodes group mode bits as an ACL mask. Check actual entries,
    # not just ls -l, and never resolve user/group names via host NSS.
    raw = os.getxattr(path, "system.posix_acl_" + ("default" if default else "access"))
    assert raw[:4] == struct.pack("<I", 2)
    entries = list(struct.iter_unpack("<HHI", raw[4:]))
    any_id = 0xffffffff
    assert entries == [(1,7 if directory else 6,any_id),(2,5 if directory and not default else 4,WEB),
                       (4,0,any_id),(16,5 if directory and not default else 4,any_id),(32,0,any_id)]


def _publish_bundle(source):
    tmp = LAB / "reviewed-next.bundle"
    _git(source, "bundle", "create", str(tmp), "HEAD", "refs/heads/main")
    tmp.chmod(0o444)
    tmp.replace(REPO)


def _history_view(dav, success, base, tip, relation):
    """Observe the real Promoter's slot as Web; no fixture Git probe runs inside this interval."""
    leaf = STATUS / slots._HISTORY_LEAF
    named_reader(leaf)
    before = list(dav.events)
    def inventory():
        return snapshot(p for root in (STATE, CONFIG, STATUS) for p in root.rglob("*") if p.is_file())
    local = inventory()
    api = as_role(WEB, "dashboard")
    dom = as_role(WEB, "dashboard-dom")
    assert api.stderr.strip() == "WEB_EXECS []" and dom.stderr.strip() == 'WEB_EXECS ["node"]'
    assert dav.events == before and inventory() == local
    responses = [json.loads(line) for line in api.stdout.splitlines()]
    assert len(responses) == 2 and responses[0] == responses[1]
    assert responses[0]["services"][0]["latest_execution"] == "succeeded"  # independent historical unit observation
    view = responses[0]["core_promotion"]
    e = view["last_checkpoint_check"]
    assert set(e) == {"scope","relation","observed_at","checkpoint_commit","source_commit","freshness"}
    assert (e["scope"], e["relation"], e["checkpoint_commit"], e["source_commit"], e["freshness"]) == (
        "local_core_history_check", relation, base, tip, "fresh")
    record = json.loads(leaf.read_bytes())
    assert record == {"version":1, "kind":"checkpoint_history", "relation":relation, "checkpoint_commit":base,
                      "source_commit":tip, "observed_at":e["observed_at"]}
    assert view["result"] == "matched_when_read" and view["observed_core_commit"] == base
    assert view["up_to_date"] is None and view["last_verified_promotion"] == success["ordered_this_run"]
    rows = json.loads(dom.stdout)
    label = {"pending_descendant":"通常の反映待ち", "base_not_in_fetched_history":"取得したCore履歴に基点なし・反映停止",
             "same_revision":"同じリビジョン"}[relation]
    assert any(r.startswith("チェックポイント履歴照合（観測時）: "+label) for r in rows)
    if relation == "base_not_in_fetched_history":
        assert not any("通常の反映待ち" in r for r in rows)
    assert f"照合した基点 / 取得した先端: {base[:12]} / {tip[:12]}" in rows
    a = success["ordered_this_run"]["base_commit"]
    assert f"基準 / 反映リビジョン: {a[:12]} / {base[:12]}" in rows
    assert any(r.startswith("最後に検証できた反映: 送信後に予定状態を確認") for r in rows)
    public = api.stdout + dom.stdout + leaf.read_text()
    assert all(s not in public for s in (str(STATE), str(REPO), PRINCIPAL, REL, TOKEN.read_text().strip(),
                                          dav.base_url, success["receipt_sha256"], success["plan_sha256"]))
    return dict(history=e, displayed_rows=rows, prior_success=[a,base], up_to_date=view["up_to_date"],
                systemd=responses[0]["services"][0]["latest_execution"],
                dashboard_extra_dav=len(dav.events)-len(before), web_execs=[[],["node"]], files_compared=len(local))


def _exercise_stale_history(cycle, dav, source, base, success):
    # X has the exact same tree as B, but no parents. Publish that history at
    # the SAME enrolled source path. Neither content equality nor an unrelated
    # ref/reflog retaining B is permission to reuse the previous checkpoint.
    other = LAB/"alternate-source"
    other.mkdir(mode=0o700)
    _git(other,"init","-b","main")
    _git(other,"config","user.name","Fixture publisher")
    _git(other,"config","user.email","fixture@example.invalid")
    (other/REL).parent.mkdir()
    (other/REL).write_bytes((source/REL).read_bytes())
    x = _commit(other,"Different root with the same managed tree")
    assert x != base and _git(other, "rev-list", "--parents", x) == x
    tree = _git(source, "rev-parse", base+"^{tree}")
    assert _git(other, "rev-parse", x+"^{tree}") == tree
    _publish_bundle(other)

    def kept_state():
        paths = [p for p in STATE.rglob("*") if p.is_file() and not p.is_relative_to(STATE/"ObsidianCore")]
        return snapshot([*paths, *[p for p in STATUS.iterdir() if p.name != slots._HISTORY_LEAF], POLICY,TOKEN,REPO])
    initial = kept_state()
    body, count = dav.body, len(dav.events)
    cache = STATE/"ObsidianCore"
    traces = []
    for retained in (True, False):
        if not retained:
            # Preserve old cache in the guarded tmpfs, outside state. Only the
            # synthetic supervisor creates this control; the writer never repairs/reseeds.
            held = STATE.parent / "317-fixture-held-first-cache"  # same checked /var/lib tmpfs as cache
            assert not held.exists() and not held.is_symlink()
            cache.rename(held)
        proc, effects = cycle(rc=2)
        assert proc.stdout == "" and proc.stderr.strip() == (
            "error: checkpoint_history=base_not_in_fetched_history; history_delivery=recorded")
        actual = json.loads(as_role(PROMOTER,"inspect-tip",base).stdout)
        assert actual == dict(tip=x, base_cached=retained, parents=[x], tree=tree)
        assert effects == [] and load_checkpoint(STATE/"checkpoint.json").last_observed_core_commit == base
        acl = {NAMES[uid]: json.loads(as_role(uid,"history-acl").stdout) for uid in (WEB,OTHER)}
        shown = _history_view(dav, success, base, x, "base_not_in_fetched_history")
        assert kept_state() == initial and dav.body == body and len(dav.events) == count
        traces.append(dict(**shown, base_cached=actual["base_cached"], fetched_tree_equals_checkpoint_tree=True,
                           cli_exit=proc.returncode, after_dav=len(dav.events), before_dav=count,
                           run_events=effects, acl=acl, live_sha256=sha(dav.body),
                           success_receipts=len(list((STATE/"receipts").iterdir()))))
    return traces


def _exercise_policy_stop(cycle, dav, head, success, protected):
    # The supervisor supplies another VALID policy as an administrator of the
    # synthetic fixture. No change to Core HEAD, checkpoint, receipts or Live.
    approved = POLICY.read_bytes()
    changed = approved.replace(b"exclude = []", b'exclude = ["98-System/paused/**"]')
    assert changed != approved
    cp = STATE / "checkpoint.json"
    assert load_checkpoint(cp).policy_sha256 == sha(approved)
    assert load_checkpoint(cp).last_observed_core_commit == head
    policy_leaf = STATUS / slots._POLICY_LEAF
    assert not policy_leaf.exists()
    artifacts = [*protected, FILES[2], TOKEN, REPO]  # older 412 slot is also independent
    stable = snapshot(artifacts)
    before_entries = set(STATUS.iterdir())
    before_plans = set((STATE / "plans").iterdir())
    before_receipts = set((STATE / "receipts").iterdir())
    before_body, before_wire = dav.body, len(dav.events)
    POLICY.write_bytes(changed)
    try:
        stop, wire = cycle(rc=2)
        assert wire == [] and stop.stdout == ""
        assert stop.stderr.strip() == f"error: {POLICY_MISMATCH_REASON}; policy_mismatch_delivery=recorded"
        assert set(STATUS.iterdir()) == before_entries | {policy_leaf}
        named_reader(policy_leaf)
        info = policy_leaf.stat()
        assert (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode), info.st_nlink) == (PROMOTER,PROMOTER,0o640,1)
        record = json.loads(policy_leaf.read_bytes())
        assert set(record) == {"version","kind","reason","observed_at","checkpoint_commit","source_commit"}
        assert record["version"] == 1 and record["kind"] == "policy_mismatch" and record["reason"] == POLICY_MISMATCH_REASON
        assert record["checkpoint_commit"] == record["source_commit"] == head
        acls = {NAMES[u]:json.loads(as_role(u, "policy-acl").stdout) for u in (WEB,OTHER)}

        # The promoter legitimately fetched the fixture's Core bundle. From this
        # point, HTTP/JS reads as the separate web role must not even update its cache.
        readers_paths = [*artifacts, POLICY, policy_leaf, *(p for p in (STATE/"ObsidianCore").rglob("*") if p.is_file())]
        before_views = snapshot(readers_paths)
        browser_raw = as_role(WEB, "dashboard-dom").stdout
        rows = json.loads(browser_raw)
        raw = as_role(WEB, "dashboard").stdout
        results = [json.loads(line) for line in raw.splitlines()]
        assert len(results) == 2 and all(r["services"][0]["latest_execution"] == "succeeded" for r in results)
        view = results[0]["core_promotion"]
        assert view == results[1]["core_promotion"] and view["result"] == "matched_when_read"
        assert view["last_verified_promotion"] == success["ordered_this_run"]
        assert view["up_to_date"] is view["last_promotion_conflict"] is None
        assert view["last_policy_mismatch"] == {
            "reason": POLICY_MISMATCH_REASON, "scope":"local_core_policy_check", "result":"stopped_before_live_io",
            "checkpoint_commit":head, "source_commit":head, "observed_at":record["observed_at"], "freshness":"fresh",
        }
        assert any(r.startswith("最後に観測したポリシー不一致:") and "Live 読み書き前に停止" in r for r in rows)
        assert any(r.startswith("最後に検証できた反映: 送信後に予定状態を確認") for r in rows)
        assert f"チェックポイント / 確認したCore: {head[:12]} / {head[:12]}" in rows
        assert any(r.startswith("ポリシー停止の観測日時: "+record["observed_at"]) for r in rows)
        assert not any(r.startswith("最後に観測した反映競合:") for r in rows)
        for private in (sha(approved),sha(changed),success["receipt_sha256"],dav.base_url,
                        str(POLICY), str(cp), TOKEN.read_text().strip(), REL, "paused/**"):
            assert private not in raw + browser_raw + policy_leaf.read_text()
        assert snapshot(readers_paths) == before_views and snapshot(artifacts) == stable
        assert set((STATE/"plans").iterdir()) == before_plans and set((STATE/"receipts").iterdir()) == before_receipts
        assert len(dav.events) == before_wire and dav.body == before_body
        trace = {"cli_exit":stop.returncode, "diagnostic":stop.stderr.strip(), "policy_digests_differ":True,
                 "source_equals_checkpoint":True, "failure_extra_dav":len(wire), "total_dav_before":before_wire,
                 "total_dav_after_views":len(dav.events), "web_reads_files_unchanged":len(before_views),
                 "fixed_leaf_acl":acls,"core_card_rows":rows,"last_verified_promotion":view["last_verified_promotion"],
                 "last_policy_mismatch":view["last_policy_mismatch"], "up_to_date":view["up_to_date"]}
    finally:
        POLICY.write_bytes(approved)  # deliberate test-supervisor operation, not automatic recovery
    return trace


@pytest.fixture(scope="module")
def experiment():
    guard_namespace()
    token = secrets.token_hex(32)
    provision(token)
    assert _policy(CONFIG) == POLICY
    os.chown(POLICY, 0, PROMOTER)
    POLICY.chmod(0o640)
    # A read-only Git bundle can be consumed across UIDs without trusting
    # somebody else's Git directory or relaxing Git ownership checks.
    source = LAB/"source"
    source.mkdir(mode=0o700)
    _git(source,"init","-b","main")
    _git(source,"config","user.email","fixture@example.invalid")
    _git(source,"config","user.name","Fixture reviewer")
    original, after = b"const version = 1;\n", b"const version = 2;\n"
    target = source/REL
    target.parent.mkdir()
    target.write_bytes(original)
    a = _commit(source,"Sync public projection from ObsidianVault")
    target.write_bytes(after)
    b = _commit(source,"Reviewed second version")
    _publish_bundle(source)
    named_reader(STATUS, directory=True)
    limits = json.loads(as_role(PROMOTER, "policy-boundary").stdout)
    assert limits == {s+":write":"PermissionError" for s in ("credential","policy","reviewed_bundle")}

    # Negative control: access ACL on the DIRECTORY alone doesn't propagate
    # across 0640 open under the service's real 0077 umask.
    as_role(PROMOTER, "seed")  # old, synthetic control records (not promotion evidence)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in FILES)
    assert json.loads(as_role(PROMOTER, "read").stdout) == [True]*3
    before_web = json.loads(as_role(WEB, "read").stdout)
    assert before_web == [False]*3
    old = snapshot(FILES)
    subprocess.run(["/usr/bin/setfacl","-m",f"d:u::rwx,d:u:{WEB}:r--,d:g::---,d:m::r--,d:o::---",STATUS],
                   check=True,timeout=5)
    named_reader(STATUS,directory=True,default=True)
    assert snapshot(FILES) == old and json.loads(as_role(WEB,"read").stdout) == [False]*3

    with promotion_dav(LAB/"tls",initial=original,principal=PRINCIPAL,token=token) as dav:
        port = urlsplit(dav.base_url).port
        as_role(PROMOTER,"bootstrap",a)
        cp = STATE/"checkpoint.json"
        assert load_checkpoint(cp).last_observed_core_commit == a
        # Each nonwriter also exercises server-side authorization independently
        # of local file access. Count 401 probes separately from real promotions.
        for uid in (WEB,OTHER):
            n = len(dav.events)
            as_role(uid,"uncredentialed",port)
            assert dav.events[n:] == [("PUT",401,'"r1"',sha(b"fixture denial probe"))] and dav.body == original
        def cycle(uid=PROMOTER, *, rc=0):
            n = len(dav.events)
            proc = as_role(uid,"cycle",port,rc=rc)
            return proc, dav.events[n:]
        dispatched, first = cycle()
        success = json.loads(dispatched.stdout)
        assert success["result"] == "promoted" and success["ordered_delivery"] == "recorded"
        assert first == [("GET",200,'"r1"',sha(original)),("PUT",204,'"r1"',sha(after)),
                         ("GET",200,'"r2"',sha(after))] and dav.body == after
        assert json.loads(as_role(WEB,"read").stdout) == [False,True,False]
        observed, audit = cycle()
        assert json.loads(observed.stdout)["audit_delivery"] == "recorded" and audit == [("GET",200,'"r2"',sha(after))]
        assert json.loads(as_role(WEB,"read").stdout) == [True,True,False]
        assert load_checkpoint(cp).last_observed_core_commit == b
        receipt = STATE/"receipts"/(success["receipt_sha256"]+".promotion-receipt.json")
        plan = STATE/"plans"/(success["plan_sha256"]+".promotion-plan.json")
        assert sha(receipt.read_bytes()) == success["receipt_sha256"] and sha(plan.read_bytes()) == success["plan_sha256"]
        protected = [cp,receipt,plan,*FILES[:2]]
        previous = snapshot(protected)
        policy_stop = _exercise_policy_stop(cycle, dav, b, success, protected)
        policy_history = identity(STATUS / slots._POLICY_LEAF)
        same = _history_view(dav, success, b, b, "same_revision")
        stale = _exercise_stale_history(cycle, dav, source, b, success)
        target.write_bytes(DESIRED)
        c = _commit(source,"Reviewed update, third version")
        _publish_bundle(source)  # fixture publisher, not the promoter
        # Inspect the normal B->C forward comparison BEFORE any Live request,
        # then continue that same process into the existing hand-edit/412 test.
        n = len(dav.events)
        with before_live(port) as running:
            assert json.loads(as_role(PROMOTER,"inspect-tip",b).stdout)["tip"] == c
            pending = _history_view(dav, success, b, c, "pending_descendant")
            assert load_checkpoint(cp).last_observed_core_commit == b and dav.body == after and len(dav.events) == n
            assert snapshot(protected) == previous
            dav.edit_on_put = HUMAN
            stdout, stderr = running.communicate("continue\n", timeout=13)
            assert running.returncode == 3 and not stdout
            assert stderr.strip() == "conflict: promotion transport conflict; conflict_delivery=recorded"
        conflict = dav.events[n:]
        assert conflict == [("GET",200,'"r2"',sha(after)),("PUT",412,'"r2"',sha(DESIRED)),
                            ("GET",200,'"r3"',sha(HUMAN))] and dav.body == HUMAN
        assert snapshot(protected) == previous
        assert load_checkpoint(cp).last_observed_core_commit == b
        assert list((STATE/"receipts").iterdir()) == [receipt]
        assert all(identity(p)[1] != old[str(p)][1] for p in FILES)
        assert all((stat.S_IMODE(p.stat().st_mode),p.stat().st_uid,p.stat().st_gid,p.stat().st_nlink)
                   == (0o640,PROMOTER,PROMOTER,1) for p in FILES)
        for p in FILES:
            named_reader(p)
        marker = STATUS/".fixture-marker"  # disposable rename control, never risk a real record
        marker.touch(mode=0o600,exist_ok=False)
        os.chown(marker,PROMOTER,PROMOTER)
        final_paths = [cp,STATE/"promotion.lock",TOKEN,POLICY,*STATE.glob("plans/*"),*STATE.glob("receipts/*"),*FILES,marker]
        stable = snapshot(final_paths)
        directory_entries = set(STATUS.iterdir())
        n = len(dav.events)
        checks, denied_exits = {}, {}
        for uid in (WEB,OTHER):
            checks[NAMES[uid]] = json.loads(as_role(uid,"acl",plan.name,receipt.name).stdout)
            denied, effects = cycle(uid,rc=2)
            assert denied.stdout == "" and not effects
            denied_exits[NAMES[uid]] = denied.returncode
        after_other = json.loads(as_role(OTHER,"read").stdout)
        after_web = json.loads(as_role(WEB,"read").stdout)
        denied_extra = len(dav.events) - n
        assert denied_extra == 0 and after_other == [False]*3 and after_web == [True]*3
        # These are new producer PROCESSES (not just the failing call's own
        # readback). The retained divergent file is re-read, never overwritten.
        replays = []
        for _ in range(2):
            attempt, events = cycle(rc=3)
            assert attempt.stderr.strip() == "conflict: promotion transport conflict; conflict_delivery=unverified"
            assert events == [("GET",200,'"r3"',sha(HUMAN))]
            replays.append(events)
        n = len(dav.events)
        raw = as_role(WEB,"dashboard").stdout
        views = [json.loads(line)["core_promotion"] for line in raw.splitlines()]
        assert len(views) == 2 and views[0] == views[1]
        view = views[0]
        assert view["result"] == "matched_when_read" and view["up_to_date"] is None
        assert view["last_verified_promotion"] == success["ordered_this_run"]
        assert (view["last_verified_promotion"]["base_commit"],view["last_verified_promotion"]["head_commit"]) == (a,b)
        incident = view["last_promotion_conflict"]
        assert (incident["base_commit"],incident["head_commit"],incident["reason"]) == (b,c,CONFLICT_REASON)
        # An independent later 412 never re-times, clears or reclassifies the local stop.
        assert view["last_policy_mismatch"] == policy_stop["last_policy_mismatch"]
        assert identity(STATUS / slots._POLICY_LEAF) == policy_history
        assert all(value not in raw for value in (token,REL,str(TOKEN),HUMAN.decode().strip(),dav.base_url,
                   success["receipt_sha256"],success["plan_sha256"],'"r3"'))
        assert len(dav.events) == n and dav.body == HUMAN and set(STATUS.iterdir()) == directory_entries
        assert snapshot(final_paths) == stable and list((STATE/"receipts").iterdir()) == [receipt]
        assert load_checkpoint(cp).last_observed_core_commit == b
        return {
            "policy_stop":policy_stop,
            "history_checks":{"same":same, "pending":pending, "stale":stale},
            "uids":{name:uid for uid,name in NAMES.items()}, "roles":checks, "promoter_denials":limits,
            "denied_cycle_exits":denied_exits, "denied_cycle_extra_dav":denied_extra,
            "no_default_web_reads":before_web, "effective_default_web_reads":after_web,
            "outsider_reads":after_other, "ordered_wire":first, "audit_wire":audit,
            "conflict_wire":conflict, "restart_wire":replays, "authorization_controls":dav.events[:2],
            "final_body_sha256":sha(dav.body), "hand_edit_sha256":sha(HUMAN),
            "prior_success":[a,b], "attempted":[b,c], "checkpoint":load_checkpoint(cp).last_observed_core_commit,
            "private_success_receipts":len(list((STATE/"receipts").iterdir())),
            "dashboard_extra_dav":len(dav.events)-n, "stable_files_compared":len(stable),
        }


def test_distinct_real_uids_and_inherited_read_only_acls(experiment):
    for name, checks in experiment["roles"].items():
        assert checks["create"] == checks["rename"] == "PermissionError"
        assert all(checks[p.name+":write"] == "PermissionError" for p in FILES)
        assert all(checks[s] == ("wrong_status_issuer" if name == NAMES[WEB] else "PermissionError")
                   for s in ("record_last_audit","record_last_ordered","record_last_conflict"))
    print("ROLE_TRACE",json.dumps({k:experiment[k] for k in ("uids","roles","promoter_denials","denied_cycle_exits",
          "denied_cycle_extra_dav","no_default_web_reads","effective_default_web_reads","outsider_reads",
          "authorization_controls")},sort_keys=True))


def test_412_readback_and_fresh_role_processes_do_not_resend(experiment):
    assert sum(m == "PUT" for m,*_ in experiment["conflict_wire"]) == 1
    assert all(m == "GET" for replay in experiment["restart_wire"] for m,*_ in replay)
    assert experiment["hand_edit_sha256"] == experiment["final_body_sha256"]
    print("CAS_TRACE",json.dumps({k:experiment[k] for k in ("ordered_wire","audit_wire","conflict_wire","restart_wire",
          "final_body_sha256","hand_edit_sha256","prior_success","attempted","checkpoint","private_success_receipts",
          "dashboard_extra_dav","stable_files_compared")},sort_keys=True))


def test_policy_digest_stop_is_separate_on_the_served_dashboard(experiment):
    trace = experiment["policy_stop"]
    assert trace["cli_exit"] == 2 and trace["failure_extra_dav"] == 0
    assert trace["last_policy_mismatch"]["source_commit"] == experiment["prior_success"][1]
    assert trace["last_verified_promotion"]["head_commit"] == experiment["prior_success"][1]
    print("POLICY_TRACE",json.dumps(trace,ensure_ascii=False,sort_keys=True))


def test_fetched_history_not_merely_a_different_sha_or_missing_cache_object(experiment):
    checks = experiment["history_checks"]
    assert checks["pending"]["history"]["source_commit"] == experiment["attempted"][1]
    assert [t["base_cached"] for t in checks["stale"]] == [True, False]
    assert all(t["run_events"] == [] and t["success_receipts"] == 1 for t in checks["stale"])
    print("HISTORY_TRACE",json.dumps(checks,ensure_ascii=False,sort_keys=True))
