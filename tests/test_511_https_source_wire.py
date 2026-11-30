"""Private HTTPS -> exact B2 commit -> offline Node -> local candidate, never a public send."""
import base64
from collections import Counter
from hashlib import sha256
import json
import os
from urllib.parse import urlsplit

import pytest

from fixture_511_https_preview import RID, enrolled
from test_local_publication_delivery import fixture, git
from obsidian_automation import b2_publication as publisher
from obsidian_automation import local_publication_preview as preview
from obsidian_automation.public_publish import PROJECTION_COMMIT_SUBJECT

pytestmark = pytest.mark.skipif(os.environ.get("OA511_HTTPS_LAB")!="1",
                                reason="requires offline Ubuntu/bwrap private HTTPS lab")


def cli(e, capsys):
    code=publisher.main(["prepare-https","--b2-state",str(e["b2"]),"--publisher-state",str(e["state"]),
        "--run-id",e["run"],"--repository-id",str(RID),"--endpoint-sha256",e["endpoint"],
        "--source-url",e["server"].url,"--reader-directory",str(e["reader"]),
        "--reader-ca-file",str(e["server"].ca_file),"--policy",str(e["config"].policy_path),
        "--publisher-revision",e["config"].publisher_revision])
    streams=capsys.readouterr()
    assert streams.err=="" and streams.out in (
        "b2_publication=candidate_bound\n","b2_publication=no_changes\n","b2_publication=unconfirmed\n")
    return code,streams.out.strip()


def controls(e, monkeypatch, fault=None):
    """Both real scripts independently check their runtime. Embed only nonsecret fixture facts."""
    server=e["server"];work=e["core_work"]
    target=work/"98-System/99-dev/validate-repo.mjs"
    tests=work/"98-System/99-dev/test/smoke.test.mjs"
    # Never copy the actual credential into JavaScript, stdout, or public content even in tests.
    deny=[str(e["profile"]),str(e["b2"]/"connections.json"),str(e["server"].ca_file),str(e["b2"]/"snapshot.sqlite3")]
    outer={k:os.readlink("/proc/self/ns/"+k) for k in ("net","pid","mnt")}
    def js(label):
        return '''
import assert from "node:assert/strict"; import fs from "node:fs"; import net from "node:net";
import {execFileSync} from "node:child_process"; import {createHash} from "node:crypto";
const deny=%s, outer=%s, digest=%s;
assert.equal(process.cwd(),"/core"); assert.equal(process.getuid(),10001);
assert.equal(process.env.HOME,"/tmp/home");
assert.equal(process.env.GIT_ALLOW_PROTOCOL,"");
for (const k of ["GIT_ASKPASS","SSH_AUTH_SOCK","OA511_READ_DIR","OA511_READ_FINGERPRINT",
                 "OA511_READ_URL","OA511_READ_REPO_ID","GIT_CONFIG_COUNT","SNAPSHOT_CREDENTIALS",
                 "NODE_OPTIONS","SSL_CERT_FILE","QA_AMBIENT_TOKEN"]) assert.equal(process.env[k],undefined,k);
for (const v of [...Object.values(process.env),...process.argv]) assert.notEqual(createHash("sha256").update(v).digest("hex"),digest);
for (const name of deny) assert.equal(fs.existsSync(name),false);
for (const fd of fs.readdirSync("/proc/self/fd")) {
  let file; try { file=fs.readlinkSync("/proc/self/fd/"+fd); }
  catch (err) { if (err.code==="ENOENT") continue; throw err; }
  assert(!deny.includes(file),"private descriptor inherited");
}
for (const [k,v] of Object.entries(outer)) assert.notEqual(fs.readlinkSync("/proc/self/ns/"+k),v);
assert.match(fs.readFileSync("/proc/self/status","utf8"),/NoNewPrivs:\\s+1/);
assert.match(fs.readFileSync("/proc/self/status","utf8"),/CapEff:\\s+0+\\n/);
assert.throws(()=>fs.accessSync("/core",fs.constants.W_OK));
assert.equal(execFileSync("git",["remote"],{encoding:"utf8"}),"");
assert.equal(fs.readFileSync("/core/98-System/view.js","utf8"),"new\\n");
const connected=await new Promise(resolve=>{const s=net.connect(%d,"127.0.0.1");
  s.on("error",()=>resolve(false)); s.on("connect",()=>{s.destroy();resolve(true);});
  s.setTimeout(1000,()=>{s.destroy();resolve(false);});});assert.equal(connected,false);
%s
''' % (json.dumps(deny),json.dumps(outer),json.dumps(sha256(server.token.encode()).hexdigest()),
       urlsplit(server.url).port,"process.exit(17);" if label==fault else "")
    target.write_text(js("validator"));tests.write_text(js("node-tests"))
    git(work,"add",target.relative_to(work).as_posix(),tests.relative_to(work).as_posix())
    git(work,"commit","-qm","Reviewed synthetic validation canaries")
    git(work,"push","--quiet","origin","HEAD:main")
    monkeypatch.setenv("QA_AMBIENT_TOKEN",server.token)
    monkeypatch.setenv("SSH_AUTH_SOCK","/nonexistent-qa-agent")
    return git(e["core"],"rev-parse","main")


def no_candidate(e):
    assert not list((e["state"]/"receipts").glob("*.json"))
    assert not list((e["state"]/"b2-handoffs").glob("*/candidate.json"))
    assert not list((e["state"]/"runs").glob("*/core"))
    assert not (e["state"]/"deliveries").exists()


def test_authenticated_smart_https_and_credential_free_node_generate_local_candidate(enrolled,monkeypatch,capsys):
    e=enrolled;server=e["server"]
    before=controls(e,monkeypatch)
    with e["profile"].open("rb") as canary_fd:
        # Even an explicitly inheritable synthetic parent fd cannot reach Node.
        os.set_inheritable(canary_fd.fileno(),True)
        assert cli(e,capsys)==(0,"b2_publication=candidate_bound")
    local=json.loads((e["state"]/"b2-handoffs"/e["run"]/"candidate.json").read_bytes())
    key=local["run_key"];tip=local["candidate_sha"];run=e["state"]/"runs"/key
    assert local["origin"]["run_id"]==e["run"] and local["origin"]["source_sha"]==e["sha"]
    assert local["core_before_sha"]==before and git(run/"source","rev-parse","HEAD")==e["sha"]
    assert git(run/"core","rev-list","--parents","-1",tip).split()==[tip,before]
    assert git(run/"core","show",tip+":98-System/view.js")=="new"
    assert not git(run/"source","remote") and not git(run/"core","remote")
    assert git(e["core"],"rev-parse","main")==before and not (e["state"]/"deliveries").exists()
    assert publisher.publication_state(e["b2"],e["state"],run_id=e["run"],repository_id=RID,
                                      endpoint_sha256=e["endpoint"])=="candidate_bound"
    assert json.loads((run/"reader-validation.json").read_bytes())["validation"]=="isolated_node_required"
    events=server.events.copy()
    auth=Counter(x["kind"] for x in events if x["authenticated"])
    assert auth["fetch-pack"]>=1 and auth["info-refs"]>=1 and auth["repo"]>=2 and auth["branch"]>=2
    assert sum(not x["authenticated"] for x in events)>0 and all(x["kind"]!="other" for x in events)
    token=server.token.encode()
    sensitive=[token,server.writer_token.encode(),base64.b64encode(server.username.encode()+b":"+token)]
    for f in e["state"].rglob("*"):
        if f.is_file(): assert all(s not in f.read_bytes() for s in sensitive)
    # Identical cached candidate still needs fresh authenticated origin and pack,
    # not a cached validation/receipt with last week's repository identity.
    server.metadata_id=RID+1
    saved=(run/"reader-validation.json").read_bytes()
    assert cli(e,capsys)==(2,"b2_publication=unconfirmed")
    assert server.events[len(events):]==[{"method":"GET","kind":"repo","authenticated":True}]
    assert (run/"reader-validation.json").read_bytes()==saved
    print("HTTPS_READER_TRACE",json.dumps(dict(run_and_fetched_commit_match=True,authenticated_requests=dict(auth),
          challenge_count=sum(not x["authenticated"] for x in events),isolated_node_checks=["validator","node --test"],
          local_candidate=True,public_ref_unchanged=True,credential_in_retained_state=False,
          same_sha_wrong_repo_on_cache="unconfirmed",checked_node_boundaries=["env","argv","credential paths","inherited fd",
          "mount/pid/net namespaces","read-only Core","no-new-privs","no capabilities","offline socket"]),sort_keys=True))


@pytest.mark.parametrize("fault",["wrong_repo_same_sha","api_sha","git_sha","git_moves_at_fetch","repo_changed_at_fetch",
                                  "writer_permission","bad_reader","rotated_reader","invalid_ca","git_redirect",
                                  "superseded_run","wrong_endpoint_pin"])
def test_no_candidate_or_node_on_source_refusal(enrolled,monkeypatch,capsys,fault,tmp_path):
    e=enrolled;server=e["server"];before=git(e["core"],"rev-parse","main")
    if fault=="wrong_repo_same_sha":server.metadata_id=RID+1
    elif fault=="api_sha":server.metadata_sha="e"*40
    elif fault=="git_sha":
        server.metadata_sha=e["sha"]
        work=e["source_work"]; (work/"note").write_text("fixture source advanced")
        git(work,"add","note");git(work,"commit","-qm","source advanced");git(work,"push","--quiet","origin","HEAD:main")
    elif fault in ("git_moves_at_fetch","rotated_reader"):
        actual=preview._git
        def change(args,**opts):
            if args[0]=="fetch":
                if fault=="rotated_reader":
                    # Semantically valid replacement profile, even same user/token;
                    # the checked profile bytes can no longer authorize the send.
                    e["profile"].write_bytes(e["profile"].read_bytes()+b"\n")
                else:
                    work=e["source_work"];(work/"late").write_text("new synthetic revision")
                    git(work,"add","late");git(work,"commit","-qm","different advertised tip")
                    git(work,"push","--quiet","origin","HEAD:main")
            return actual(args,**opts)
        monkeypatch.setattr(preview,"_git",change)
    elif fault=="repo_changed_at_fetch":server.metadata_changes_after_fetch=True
    elif fault=="git_redirect":server.redirect_git=True
    elif fault=="writer_permission":server.writable=True
    elif fault=="bad_reader":
        record=json.loads(e["profile"].read_bytes()); record["token"]="invalid-fixture-credential"
        e["profile"].write_text(json.dumps(record))
    elif fault=="invalid_ca":
        # Use the actual system roots (which don't include this fixture CA).
        server.ca_file="/etc/ssl/certs/ca-certificates.crt"
    elif fault=="superseded_run":
        assert e["submit"]()!=e["run"];server.events.clear()
    elif fault=="wrong_endpoint_pin":e["endpoint"]="7"*64
    monkeypatch.setattr(preview,"_run_publisher",lambda *a,**kw:pytest.fail("must refuse before candidate/Node"))
    assert cli(e,capsys)==(2,"b2_publication=unconfirmed")
    assert git(e["core"],"rev-parse","main")==before;no_candidate(e)
    pack=sum(x["kind"]=="fetch-pack" for x in server.events)
    if fault in ("repo_changed_at_fetch","git_moves_at_fetch"):assert pack==1
    elif fault in ("git_sha","rotated_reader"):assert pack==0 and any(x["kind"]=="info-refs" and x["authenticated"] for x in server.events)
    elif fault=="git_redirect":
        assert pack==0 and any(x["kind"]=="info-refs" for x in server.events)
        assert all(x["kind"]!="other" for x in server.events)
    else:
        assert not any(x["kind"] in ("info-refs","fetch-pack","upload-pack") for x in server.events)
        if fault in ("wrong_endpoint_pin","superseded_run","invalid_ca"):assert not server.events
    print("HTTPS_REFUSAL",json.dumps(dict(case=fault,retained_candidates=0,authenticated_packs=pack,node_calls=0)))


@pytest.mark.parametrize("phase",["validator","node-tests"])
def test_both_real_node_checks_are_mandatory(enrolled,monkeypatch,phase,capsys):
    e=enrolled;before=controls(e,monkeypatch,fault=phase)
    assert cli(e,capsys)==(2,"b2_publication=unconfirmed")
    assert any(x["authenticated"] and x["kind"]=="fetch-pack" for x in e["server"].events)
    assert git(e["core"],"rev-parse","main")==before;no_candidate(e)


@pytest.mark.parametrize("reject_test", [False, True])
def test_exact_noop_requires_validation_but_never_commits(enrolled,monkeypatch,capsys,reject_test):
    e=enrolled
    controls(e,monkeypatch,fault="node-tests" if reject_test else None)
    work=e["core_work"]
    (work/"98-System/view.js").write_bytes((e["source_work"]/"98-System/view.js").read_bytes())
    git(work,"add","98-System/view.js"); git(work,"commit","-qm",PROJECTION_COMMIT_SUBJECT)
    git(work,"push","--quiet","origin","HEAD:main")
    before=git(e["core"],"rev-parse","main")
    result=cli(e,capsys)
    assert any(x["authenticated"] and x["kind"]=="fetch-pack" for x in e["server"].events)
    if reject_test:
        assert result==(2,"b2_publication=unconfirmed")
        no_candidate(e)
        assert not list(e["state"].glob("runs/*/reader-validation.json"))
    else:
        assert result==(0,"b2_publication=no_changes")
        binding=json.loads((e["state"]/"b2-handoffs"/e["run"]/"candidate.json").read_bytes())
        run=e["state"]/"runs"/binding["run_key"]
        assert binding["candidate_sha"] is None and binding["core_before_sha"]==before
        assert (run/"reader-validation.json").is_file() and git(run/"core","rev-parse","HEAD")==before
    assert git(e["core"],"rev-parse","main")==before and not (e["state"]/"deliveries").exists()


def test_cached_plan_rechecks_public_base_before_new_run_binding(enrolled,monkeypatch,capsys):
    e=enrolled
    controls(e,monkeypatch)
    assert cli(e,capsys)==(0,"b2_publication=candidate_bound")
    first=e["state"]/"b2-handoffs"/e["run"]/"candidate.json"
    original=first.read_bytes()
    e["run"]=e["submit"]()
    e["server"].events.clear()
    cached=preview._cached
    def move_after_cache_check(*args,**kw):
        result=cached(*args,**kw)
        work=e["core_work"]
        (work/"readme").write_text("advanced synthetic public base")
        git(work,"add","readme"); git(work,"commit","-qm","independent fixture commit")
        git(work,"push","--quiet","origin","HEAD:main")
        return result
    monkeypatch.setattr(preview,"_cached",move_after_cache_check)
    monkeypatch.setattr(preview,"_run_publisher",lambda *a,**kw:pytest.fail("expected an existing validated plan"))
    assert cli(e,capsys)==(2,"b2_publication=unconfirmed")
    assert any(x["authenticated"] and x["kind"]=="fetch-pack" for x in e["server"].events)
    assert first.read_bytes()==original and not (e["state"]/"b2-handoffs"/e["run"]/"candidate.json").exists()
