const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const root = path.join(__dirname, "../src/obsidian_automation/webui_design_v1");
const html = fs.readFileSync(path.join(root, "periodic_preview.html"), "utf8");
const script = fs.readFileSync(path.join(root, "periodic_preview.js"), "utf8");
const token = "1".repeat(112), hash = "a".repeat(64);
const session = {version:1, authority:"preview_only", can_execute:false, csrf_token:token};
const plan = {action:"create_if_absent", template_sha256:hash, content_sha256:hash};
const ready = {version:1, kind:"periodic_dry_run", date_jst:"2024-02-29", status:"preview_ready",
  reason:"pair_planned", can_execute:false, daily:plan, monthly:plan};
const reply = (status, body) => ({status, json:async()=>body});
function panel(fetch) {
  const elements = {};
  for (const id of ["periodic-preview-run", "periodic-preview-status"]) {
    const handlers = {};
    elements[id] = {disabled:false, textContent:"", handlers, addEventListener:(event, fn)=>handlers[event]=fn};
  }
  vm.runInNewContext(script, {document:{getElementById:id=>elements[id]}, fetch, AbortSignal, Date, Number});
  return {elements, click:()=>elements["periodic-preview-run"].handlers.click()};
}
test("served fragment has stand-alone card and preview script, with no startup request", async()=>{
  assert.match(html,/id="periodic-preview-run"/); assert.match(html,/id="periodic-preview-status"/);
  assert.match(html,/src="\/static\/periodic-preview\.js"/);
  let calls=0; panel(async()=>{calls++;}); assert.equal(calls,0);
});
test("one explicit click performs session GET then exact empty-object POST", async()=>{
  const calls=[];
  const p=panel(async(url, options)=>{calls.push([url,options]); return url.endsWith("operation-session") ? reply(200,session) : reply(200,ready);});
  await p.click();
  assert.deepEqual(calls.map(c=>[c[0],c[1].method]),[
    ["/api/v1/operation-session","GET"],["/api/v1/periodic/previews","POST"]]);
  assert.equal(calls[1][1].body,"{}");
  assert.equal(calls[1][1].headers["X-Obsidian-CSRF"],token);
  for (const [,o] of calls) assert.deepEqual([o.credentials,o.redirect,o.cache],["same-origin","error","no-store"]);
  assert.match(p.elements["periodic-preview-status"].textContent,/明示的な試算.*書込なし.*設定不変.*日次: 未存在のため作成候補.*月次: 未存在のため作成候補/);
  assert.doesNotMatch(p.elements["periodic-preview-status"].textContent,/created|verified/i);
});
test("new failure erases old plan; no private field or automatic retry", async()=>{
  let observation={...ready,daily:{action:"preserve",template_sha256:null,content_sha256:null}}, n=0;
  const p=panel(async url=>{n++;return url.endsWith("operation-session")?reply(200,session):reply(200,observation);});
  await p.click();
  assert.match(p.elements["periodic-preview-status"].textContent,/日次: 既存を保持する候補/);
  observation={...ready,extra:"private"};
  await p.click();
  assert.equal(n,4);
  assert.doesNotMatch(p.elements["periodic-preview-status"].textContent,/private|作成候補/);
  assert.match(p.elements["periodic-preview-status"].textContent,/確認できません/);
});
test("single flight, blocked closed reasons, malformed and lost response fail closed", async()=>{
  let done; const entered=new Promise(r=>done=r); let count=0;
  const p=panel(async(url)=>{count++; if(url.endsWith("operation-session")) return reply(200,session);
    await entered; return reply(200,{...ready,status:"preview_blocked",reason:"jobs_busy",daily:null,monthly:null});});
  const first=p.click(); await Promise.resolve(); await Promise.resolve();
  const second=p.click(); done(); await Promise.all([first,second]); assert.equal(count,2);
  assert.match(p.elements["periodic-preview-status"].textContent,/jobs_busy/);
  const bad=panel(async(url)=>url.endsWith("operation-session")?reply(200,session):reply(200,{...ready,reason:"server secret"}));
  await bad.click(); assert.match(bad.elements["periodic-preview-status"].textContent,/確認できません/);
  const lost=panel(async(url)=>url.endsWith("operation-session")?reply(200,session):{status:0,json:async()=>ready});
  await lost.click(); assert.match(lost.elements["periodic-preview-status"].textContent,/確認できません/);
});
