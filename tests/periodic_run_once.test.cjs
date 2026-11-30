const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const root = path.join(__dirname, "../src/obsidian_automation/webui_design_v1");
const scripts = ["note_run_once","periodic_run_once"].map(n => fs.readFileSync(path.join(root,n+".js"),"utf8"));
const rid = "a".repeat(32), day = "2024-02-29", key = "periodic-run-once-pending", token = "1".repeat(112);
const session = {version:1,authority:"preview_only",can_execute:false,csrf_token:token};
const receipt = (status,reason,daily,monthly) => ({request_id:rid,date_jst:day,status,reason,daily,monthly});
const reply = (status,value) => ({status,json:async()=>value});
function panel(fetch,map=new Map()) {
  const el={};
  for (const n of ["request-id","visible-id","generate-id","run-status","run","lookup","new-operation"]) {
    const handlers={}; el[n]={value:"",textContent:"",disabled:false,handlers,addEventListener:(e,f)=>handlers[e]=f};
  }
  const context={document:{getElementById:n=>el[n.replace("periodic-","")]},fetch,AbortSignal,
    sessionStorage:{getItem:k=>map.get(k)??null,removeItem:k=>map.delete(k),setItem:(k,v)=>map.set(k,v)},
    crypto:{getRandomValues:b=>b.fill(1)}};
  scripts.forEach(s=>vm.runInNewContext(s,context));
  return {el,click:n=>el[n].handlers.click(),text:()=>el["run-status"].textContent};
}
test("posts only request ID, is single-flight, and records queued receipt without inviting replay",async()=>{
  const map=new Map(), calls=[]; let enter,finish;
  const entered=new Promise(r=>enter=r);
  const p=panel(async(url,o)=>{calls.push([url,o]); if(o.method==="GET")return reply(200,session);
    assert.deepEqual(JSON.parse(o.body),{request_id:rid}); enter(); return new Promise(r=>finish=()=>r(reply(202,{decision:"accepted",receipt:receipt("queued","accepted",null,null)})));
  },map);
  p.el["request-id"].value=rid; const first=p.click("run"); await entered;
  await p.click("run"); await p.click("new-operation"); finish(); await first;
  assert.deepEqual(calls.map(([u,o])=>[u,o.method]),[["/api/v1/operation-session","GET"],["/api/v1/periodic/runs","POST"]]);
  assert.equal(p.el["new-operation"].disabled,true);
});
test("reload only looks up; preserves first date and describes role history",async()=>{
  const map=new Map([[key,JSON.stringify({request_id:rid,date_jst:day})]]);
  const calls=[];
  const p=panel(async(url,o)=>{calls.push([url,o.method]);return reply(200,receipt("confirmed","current_pair_checked","preserved","reconciled"));},map);
  assert.deepEqual(calls,[]);
  await p.click("lookup"); assert.match(p.text(),/日次: 既存ノートを確認 · 月次: 作成記録を照合/);
  assert.deepEqual(calls,[["/api/v1/periodic/requests/"+rid,"GET"]]);
  assert.equal(p.el["new-operation"].disabled,false);
  assert.deepEqual(JSON.parse(map.get(key)),{request_id:rid,date_jst:day});
});
for(const bad of [
  receipt("confirmed","current_pair_checked","created_verified","blocked"),
  {...receipt("confirmed","current_pair_checked","preserved","reconciled"),extra:"x"},
  receipt("incomplete","jobs_busy","blocked","not_attempted"),
  receipt("incomplete","role_not_confirmed","not_attempted","blocked"),
  receipt("incomplete","role_not_confirmed","created_verified",null)
]) test(`rejects impossible ${bad.status}/${bad.reason}/${bad.daily}/${bad.monthly} receipt`,async()=>{
  const map=new Map([[key,JSON.stringify({request_id:rid,date_jst:day})]]);
  const p=panel(async()=>reply(200,bad),map); await p.click("lookup");
  assert.match(p.text(),/検証できません/); assert.equal(p.el["new-operation"].disabled,true);
});
test("an incomplete pair with one verified create is not a clean refusal or an invitation to resubmit",async()=>{
  const p=panel(async()=>reply(200,receipt("incomplete","date_changed","created_verified","not_attempted")));
  p.el["request-id"].value=rid; await p.click("lookup");
  assert.match(p.text(),/未完了.*日次: 新規作成を確認 · 月次: 未試行.*別のIDで再送せず/);
  assert.equal(p.el["new-operation"].disabled,true);
});
