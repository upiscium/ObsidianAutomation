"""Private lab only. Never provision a service UID, group, ACL or credential on a host."""
from __future__ import annotations

import json
import os
import pwd
import selectors
import socket
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

PROMOTER, WEB, OTHER = 10021, 10022, 10023
NAMES = {PROMOTER: "obsidian-core-promoter", WEB: "obsidian-admin-web", OTHER: "obsidian-ai-sync"}
LAB = Path("/work/317-lab")
REPO = LAB / "reviewed.bundle"
STATE = Path("/var/lib/obsidian-core-promotion")
STATUS = Path("/var/lib/obsidian-core-promotion-status")
CONFIG = Path("/etc/obsidian-core-promotion")
TOKEN = CONFIG / "nextcloud.password"
POLICY = CONFIG / "public-export.toml"
PRINCIPAL = "fixture-promoter"


def guard_namespace():
    """Fail closed even with a mistaken opt-in: the absolute paths below must be disposable mounts."""
    if (os.environ.get("OA317_DISPOSABLE_UIDS") != "1" or sys.flags.optimize or sys.platform != "linux"
            or socket.gethostname() != "oa317-qa" or {n for _, n in socket.if_nameindex()} != {"lo"}
            or not os.statvfs("/").f_flag & os.ST_RDONLY
            or not Path(__file__).resolve().is_relative_to("/work/src-tree/tests")):
        raise RuntimeError("requires the isolated #317 runner")
    for kind in ("uid", "gid"):
        rows = [tuple(map(int, line.split())) for line in Path(f"/proc/self/{kind}_map").read_text().splitlines()]
        if not any(i == 0 and o > 0 for i, o, n in rows) or not all(
                any(i <= role < i+n for i, _, n in rows) for role in NAMES):
            raise RuntimeError("requires remapped fixture identities")
    mounts = [line.split(" - ") for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    for dest in ("/etc", "/var/lib", "/work", "/tmp"):
        if [r.split()[0] for l, r in mounts if l.split()[4] == dest] != ["tmpfs"]:
            raise RuntimeError("requires private tmpfs")
        for l, _ in mounts:
            name = l.split()[4]
            if name.startswith(dest + "/") and name not in ("/etc/hostname", "/etc/hosts", "/etc/resolv.conf"):
                raise RuntimeError("unexpected child mount")


def _new(path, text, mode):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode), "w") as f:
        f.write(text)


def provision(token: str):
    guard_namespace()
    assert os.getresuid() == (0, 0, 0)
    # Only NEW paths on explicitly checked, private mounts. No NSS or ACL changes to the host.
    _new(Path("/etc/passwd"), "root:x:0:0:fixture:/nonexistent:/bin/false\n" + "".join(
        f"{name}:x:{uid}:{uid}:fixture:/nonexistent:/bin/false\n" for uid, name in NAMES.items()), 0o644)
    _new(Path("/etc/group"), "root:x:0:\n" + "".join(f"{name}:x:{uid}:\n" for uid, name in NAMES.items()), 0o644)
    _new(Path("/etc/nsswitch.conf"), "passwd: files\ngroup: files\nhosts: files\n", 0o644)
    for path, owner, group, mode in (
            (LAB, 0, 0, 0o755), (CONFIG, 0, PROMOTER, 0o750),
            (STATE, PROMOTER, PROMOTER, 0o700), (STATUS, PROMOTER, PROMOTER, 0o700)):
        path.mkdir(mode=mode)
        os.chown(path, owner, group)
        path.chmod(mode)
    _new(TOKEN, token+"\n", 0o600)
    os.chown(TOKEN, 0, PROMOTER)
    TOKEN.chmod(0o640)
    subprocess.run(["/usr/bin/setfacl", "-m", f"u:{WEB}:r-x,g::---,m::r-x,o::---", STATUS],
                   check=True, timeout=5)


def _launch_args(uid, op, args):
    guard_namespace()
    assert os.getresuid() == (0,)*3 and uid in NAMES
    env = {"PATH": "/opt/qa/bin:/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
           "OA317_DISPOSABLE_UIDS":"1", "PYTHONPATH":"/work/src-tree/src",
           "GIT_TERMINAL_PROMPT":"0", "GIT_ALLOW_PROTOCOL":"file", "GIT_CONFIG_NOSYSTEM":"1",
           "GIT_CONFIG_GLOBAL":"/dev/null", "SSL_CERT_FILE":str(LAB/"tls/server.crt")}
    return dict(args=[sys.executable, "-B", str(Path(__file__).resolve()), str(uid), op, *map(str,args)],
                cwd="/work/src-tree", env=env, user=uid, group=uid, extra_groups=[], umask=0o077,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def as_role(uid, op, *args, rc=0):
    p = subprocess.run(**_launch_args(uid, op, args), timeout=18)
    assert p.returncode == rc, f"{op}, uid={uid}, exit={p.returncode}: {p.stderr[-1200:]}"
    return p


@contextmanager
def before_live(port):
    """Supervisor rendezvous after normal plan admission, before the real credential load or DAV."""
    with subprocess.Popen(**_launch_args(PROMOTER, "cycle-before-live", [port]), stdin=subprocess.PIPE) as proc:
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                assert sel.select(10), "no planned promotion"
            assert proc.stdout.readline() == "before-live\n", "did not reach pending comparison"
            yield proc
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()  # EOF is refusal, not permission to proceed
            proc.wait(timeout=16)


def _guard_child(uid):
    guard_namespace()
    assert uid in NAMES and pwd.getpwnam(NAMES[uid]).pw_uid == uid
    assert os.getresuid() == os.getresgid() == (uid,)*3 and os.getgroups() == []
    fields = dict(l.split(":",1) for l in Path("/proc/self/status").read_text().splitlines())
    assert all(int(fields[name],16) == 0 for name in ("CapEff","CapPrm","CapAmb","CapInh"))
    assert int(fields["NoNewPrivs"]) == 1 and fields["Umask"].strip() == "0077"


def _samples():
    from obsidian_automation.core_audit_observation import CoreAuditObservation
    from obsidian_automation.core_ordered_observation import CoreConflictObservation, CoreOrderedObservation
    t = datetime(2000, 1, 1, tzinfo=timezone.utc)
    return (CoreAuditObservation(t, "1"*40, "5"*64, 1, 0, "3"*64),
            CoreOrderedObservation(t, "1"*40, "2"*40, "3"*64, "4"*64, 1, 0, 0),
            CoreConflictObservation(t, "1"*40, "2"*40, "3"*64, "5"*64))


def _refused(call, errors=(PermissionError,)):
    try:
        result = call()
    except errors as exc:
        return type(exc).__name__ if not isinstance(exc, ValueError) else str(exc)
    if type(result) is int:
        os.close(result)
    raise AssertionError("operation was not refused")


def _role(uid, op, args):
    _guard_child(uid)
    from obsidian_automation import core_audit_status_file as handoff
    from obsidian_automation import managed_promotion_deployment as managed
    from obsidian_automation.promotion_bootstrap import bootstrap_production_checkpoint
    from test_promotion_deployment import _local_git_runner
    writers = (handoff.record_last_audit, handoff.record_last_ordered, handoff.record_last_conflict)
    readers = (handoff.read_last_audit, handoff.read_last_ordered, handoff.read_last_conflict)
    leaves = tuple(STATUS/n for n in (handoff._LEAF, handoff._ORDERED_LEAF, handoff._CONFLICT_LEAF))
    if op == "policy-boundary":
        assert uid == PROMOTER
        checks = {}
        for label, path in (("policy", POLICY), ("credential", TOKEN), ("reviewed_bundle", REPO)):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            os.close(fd)
            checks[label+":write"] = _refused(lambda:os.open(path,os.O_WRONLY | os.O_NOFOLLOW))
        print(json.dumps(checks,sort_keys=True))
        return
    if op == "seed":
        assert uid == PROMOTER
        for write, record in zip(writers, _samples()):
            write(record)
        return
    if op == "read":
        print(json.dumps([f() is not None for f in readers]))
        return
    if op == "bootstrap":
        assert uid == PROMOTER
        bootstrap_production_checkpoint(state_root=STATE,config_path=POLICY,core_commit=args[0],
                                        repository_url=str(REPO),git_runner=_local_git_runner)
        return
    if op == "inspect-tip":
        assert uid == PROMOTER and len(args) == 1
        base = args[0]
        assert len(base) == 40 and all(c in "0123456789abcdef" for c in base)
        def local(argv, data=""):
            return subprocess.run(["git", *argv], cwd=STATE/"ObsidianCore", input=data,
                                  check=True, capture_output=True, text=True, timeout=4).stdout.strip()
        tip = local(["rev-parse", "--verify", "refs/remotes/origin/main^{commit}"])
        found = local(["cat-file", "--batch-check=%(objectname) %(objecttype)"], base+"\n")
        assert found in (base+" missing", base+" commit")
        print(json.dumps(dict(tip=tip, tree=local(["rev-parse", tip+"^{tree}"]),
                              parents=local(["rev-list", "--parents", tip]).splitlines(), base_cached=found.endswith(" commit"))))
        return
    if op in ("cycle", "cycle-before-live"):
        # Use synthetic Git; real transport, TLS, fixed sink and role lookup.
        port = int(args[0])
        cycle = managed.run_promotion_cycle
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(patch.object(managed, "run_promotion_cycle", lambda **opts: cycle(
                **opts, repository_url=str(REPO), git_runner=_local_git_runner)))
            if op == "cycle-before-live":
                read = managed._deployment._read_password
                def paused(path):
                    print("before-live", flush=True)
                    with selectors.DefaultSelector() as sel:
                        sel.register(sys.stdin, selectors.EVENT_READ)
                        if not sel.select(14) or sys.stdin.readline() != "continue\n":
                            raise OSError("fixture supervisor did not continue")
                    return read(path)
                stack.enter_context(patch.object(managed._deployment, "_read_password", paused))
            sys.exit(managed.main(["--core-audit-status", "--core-ordered-status", "--username", PRINCIPAL,
                                  "--base-url", f"https://127.0.0.1:{port}/dav/Vault", "--timeout", "3"]))
    if op == "uncredentialed":
        import http.client
        assert uid in (WEB, OTHER)
        conn = http.client.HTTPSConnection("127.0.0.1", int(args[0]), timeout=3)
        try:
            conn.request("PUT", "/dav/Vault/98-System/task.js", body=b"fixture denial probe",
                         headers={"If-Match": '"r1"'})
            r = conn.getresponse()
            assert r.status == 401 and not r.read()
        finally:
            conn.close()
        return
    if op in ("policy-acl", "history-acl"):
        from obsidian_automation.core_audit_observation import CoreCheckpointHistory, CorePolicyMismatch
        assert uid in (WEB, OTHER)
        if op == "policy-acl":
            stop, write, name = handoff.read_last_policy_mismatch(), handoff.record_last_policy_mismatch, handoff._POLICY_LEAF
            probe = CorePolicyMismatch(datetime.now(timezone.utc), "a"*40, "a"*40)
        else:
            stop, write, name = handoff.read_checkpoint_history(), handoff.record_checkpoint_history, handoff._HISTORY_LEAF
            probe = CoreCheckpointHistory(datetime.now(timezone.utc), "a"*40, "a"*40, "same_revision")
        assert (stop is None) == (uid == OTHER)
        leaf = STATUS / name
        if uid == OTHER:
            assert _refused(lambda:os.open(leaf,os.O_RDONLY)) == "PermissionError"
        else:
            assert leaf.read_bytes()
        assert _refused(lambda:os.open(leaf,os.O_WRONLY)) == "PermissionError"
        denial = _refused(lambda:write(probe), (ValueError, PermissionError))
        assert denial == ("wrong_status_issuer" if uid == WEB else "PermissionError")
        print(json.dumps({"readable": stop is not None, "api_write": denial, "open_write": "PermissionError"}))
        return
    if op in ("dashboard", "dashboard-dom"):
        from test_317_ordered_dashboard import _serving
        from test_admin_dashboard import response
        assert uid == WEB
        execs = []
        def note_exec(event, args):
            if event in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.system"):
                execs.append(os.fsdecode(args[0]))
        sys.addaudithook(note_exec)
        with _serving(observer=lambda:[{"id":"core-promotion","latest_execution":"succeeded",
                                       "health":"observed_success","label":"Core Promotion","schedule":"scheduled"}],
                      ai_observer=lambda:{"freshness":"unavailable"}, core_observer=readers[0],
                      core_ordered_observer=readers[1],core_conflict_observer=readers[2],
                      core_policy_observer=handoff.read_last_policy_mismatch,
                      core_history_observer=handoff.read_checkpoint_history) as app:
            if op == "dashboard-dom":
                # Execute the exact JS served by this UID's Dashboard; only the DOM is simulated.
                p = subprocess.run(["node", str(Path(__file__).with_name("core_conflict_card.cjs")),
                                    str(app.server_port)], capture_output=True, text=True, timeout=8, check=True)
                print(p.stdout.strip())
            else:
                for _ in range(2):
                    code, _, raw = response(app)
                    assert code == 200
                    print(raw.decode())
        expected = ["node"] if op == "dashboard-dom" else []
        assert execs == expected
        print("WEB_EXECS "+json.dumps(execs), file=sys.stderr)
        return
    if op == "acl":
        assert uid in (WEB, OTHER)
        feedback = {}
        for p in leaves:
            if uid == WEB:
                assert p.read_bytes()  # same real inode also refused for writes below
            else:
                feedback[p.name+":read"] = _refused(lambda:os.open(p,os.O_RDONLY))
            feedback[p.name+":write"] = _refused(lambda:os.open(p,os.O_WRONLY | os.O_NOFOLLOW))
        now = datetime.now(timezone.utc)+timedelta(seconds=5)
        for func, data, stamp in zip(writers,_samples(),("observed_at","verified_at","observed_at")):
            # Valid newer inputs. Refusal must be custody/identity, not invalid JSON or an older time.
            feedback[func.__name__] = _refused(lambda:func(replace(data, **{stamp: now})),
                                               (ValueError,PermissionError))
            assert feedback[func.__name__] == ("wrong_status_issuer" if uid == WEB else "PermissionError")
        feedback["create"] = _refused(lambda:os.open(STATUS/f".denied-{uid}",os.O_CREAT | os.O_EXCL | os.O_WRONLY,0o600))
        feedback["rename"] = _refused(lambda:os.rename(STATUS/".fixture-marker", STATUS/f".moved-{uid}"))
        # Supervisor independently verified all these exact files exist.
        for label, p in (("credential",TOKEN), ("policy",POLICY), ("checkpoint",STATE/"checkpoint.json"),
                         ("private_lock",STATE/"promotion.lock"), ("private_plan",STATE/"plans"/args[0]),
                         ("private_receipt",STATE/"receipts"/args[1])):
            for mode,key in ((os.O_RDONLY,"read"),(os.O_WRONLY,"write")):
                feedback[label+":"+key] = _refused(lambda:os.open(p,mode))
        print(json.dumps(feedback,sort_keys=True))
        return
    raise ValueError("unknown fixture operation")


if __name__ == "__main__":
    _role(int(sys.argv[1]), sys.argv[2], sys.argv[3:])
