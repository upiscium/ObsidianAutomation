const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const root = path.join(__dirname, "../src/obsidian_automation/webui_design_v1");
const html = fs.readFileSync(path.join(root, "periodic_settings.html"), "utf8");
const script = ["note_schedule_settings.js","periodic_settings.js"].map(file=>fs.readFileSync(path.join(root,file),"utf8")).join("\n");
const revision = "a".repeat(64), token = "1".repeat(112);
const dto = (extra={}) => ({version:1,feature:"periodic",timezone:"Asia/Tokyo",revision,mode:"off",
  effective_mode:"off",source_state:"available",can_dry_run:true,can_enable_on:true,
  anchor_local_time:"04:00",interval_seconds:60,next_due_at:null,last_attempted:null,last_verified:null,...extra});
const reply = (status, body) => ({status,json:async()=>body});
function panel(fetch) {
  const elements = {};
  for (const name of ["load","save","mode","anchor","interval","status","history"]) {
    const handlers={}; elements["periodic-settings-"+name]={disabled:true,value:"",textContent:"",
      handlers,querySelector:()=>null,addEventListener:(event,fn)=>handlers[event]=fn};
  }
  vm.runInNewContext(script,{document:{getElementById:id=>elements[id]},fetch,AbortSignal,Date,Number});
  return {elements,click:n=>elements["periodic-settings-"+n].handlers.click()};
}
const session={version:1,authority:"preview_only",can_execute:false,csrf_token:token,expires_in_seconds:120};
test("stand-alone Japanese card is explicit-load only and names script",async()=>{
  for (const name of ["load","save","mode","anchor","interval","status"]) assert.match(html,new RegExp(`id="periodic-settings-${name}"`));
  assert.match(html,/src="\/static\/periodic-settings\.js"/);
  assert.match(html,/min="60" max="86400" step="60"/);
  let calls=0; panel(async()=>{calls++;}); assert.equal(calls,0);
});
test("explicit load then save uses session GET and exact revision-bound settings body; double click is single-flight",async()=>{
  const calls=[];
  const p=panel(async(url,o)=>{calls.push([url,o]); if(o.method==="GET"&&url.endsWith("operation-session")) return reply(200,session);
    if(o.method==="GET") return reply(200,dto());
    return reply(200,dto({mode:"dry_run",effective_mode:"dry_run",next_due_at:"2026-02-03T01:00:00+00:00"}));});
  await p.click("load"); p.elements["periodic-settings-mode"].value="dry_run";
  const first=p.click("save"); const second=p.click("save"); await Promise.all([first,second]);
  assert.deepEqual(calls.map(([u,o])=>[u,o.method]),[
    ["/api/v1/periodic/settings","GET"],["/api/v1/operation-session","GET"],["/api/v1/periodic/settings","POST"]]);
  const post=calls[2][1];
  assert.deepEqual(JSON.parse(post.body),{mode:"dry_run",anchor_local_time:"04:00",interval_seconds:60,revision});
  assert.equal(post.headers["X-Obsidian-CSRF"],token);
  for(const [,o] of calls) assert.deepEqual([o.credentials,o.cache,o.redirect],["same-origin","no-store","error"]);
  assert.match(p.elements["periodic-settings-status"].textContent,/保存済み: dry_run/);
  assert.match(p.elements["periodic-settings-status"].textContent,/有効状態/);
});
test("stale revision conflict never repeats POST and requires explicit fresh GET",async()=>{
  const calls=[]; const p=panel(async(url,o)=>{calls.push([url,o]); if(url.endsWith("operation-session"))return reply(200,session);
    if(o.method==="POST")return reply(409,{secret:"hidden"}); return reply(200,dto());});
  await p.click("load"); await p.click("save");
  assert.equal(calls.filter(([,o])=>o.method==="POST").length,1);
  assert.match(p.elements["periodic-settings-status"].textContent,/明示的に再読み込み/);
  assert.doesNotMatch(p.elements["periodic-settings-status"].textContent,/secret/);
  await p.click("load");
  assert.equal(calls.filter(([,o])=>o.method==="GET"&&o!==undefined).filter(([u])=>u==="/api/v1/periodic/settings").length,2);
});
test("unknown server strings are hidden and dry-run is not reported as creation",async()=>{
  const bad=panel(async()=>reply(200,dto({mode:"private secret"})));
  await bad.click("load");
  assert.doesNotMatch(bad.elements["periodic-settings-status"].textContent,/private|secret/);
  const attempted={mode:"dry_run",date_jst:"2026-02-03",admitted_at:"2026-02-03T01:00:00+00:00",
    confirmed_at:null,status:"preview_ready",reason:"pair_planned",daily:"create_if_absent",monthly:"preserve"};
  const p=panel(async()=>reply(200,dto({last_attempted:attempted})));
  await p.click("load");
  assert.match(p.elements["periodic-settings-history"].textContent,/試算/);
  assert.match(p.elements["periodic-settings-history"].textContent,/作成候補/);
  assert.doesNotMatch(p.elements["periodic-settings-history"].textContent,/作成確認済み/);
});
test("receipt DTO accepts confirmed backend shape and labels verified effects separately",async()=>{
  const confirmed={mode:"on",date_jst:"2026-02-03",admitted_at:"2026-02-03T01:00:00+00:00",
    confirmed_at:"2026-02-03T01:01:00+00:00",status:"confirmed",reason:"current_pair_checked",
    daily:"preserved",monthly:"created_verified"};
  const p=panel(async()=>reply(200,dto({mode:"on",effective_mode:"off",can_enable_on:false,
    last_attempted:confirmed,last_verified:confirmed})));
  await p.click("load");
  assert.match(p.elements["periodic-settings-history"].textContent,/最終試行/);
  assert.match(p.elements["periodic-settings-history"].textContent,/最終確認/);
  assert.match(p.elements["periodic-settings-history"].textContent,/保持確認済み/);
  assert.match(p.elements["periodic-settings-history"].textContent,/作成確認済み/);
  assert.equal(p.elements["periodic-settings-mode"].disabled,false);
  p.elements["periodic-settings-mode"].value="off";
  assert.equal(p.elements["periodic-settings-save"].disabled,false);
});
test("inconsistent and unknown receipt DTOs fail closed",async()=>{
  const base={mode:"dry_run",date_jst:"2026-02-03",admitted_at:"2026-02-03T01:00:00+00:00",
    confirmed_at:null,status:"preview_ready",reason:"pair_planned",daily:"create_if_absent",monthly:"preserve"};
  for (const attempted of [
    {...base,extra:"unknown"}, {...base,status:"confirmed"}, {...base,reason:"secret"},
    {...base,mode:"on"}, {...base,status:"preview_blocked",reason:"unknown_reason"}
  ]) {
    const p=panel(async()=>reply(200,dto({last_attempted:attempted})));
    await p.click("load");
    assert.match(p.elements["periodic-settings-status"].textContent,/明示的に再読み込み/);
  }
});
test("invalid source/effective pair and cadence are rejected, preserving no stale history",async()=>{
  const confirmed={mode:"on",date_jst:"2026-02-03",admitted_at:"2026-02-03T01:00:00+00:00",
    confirmed_at:"2026-02-03T01:01:00+00:00",status:"confirmed",reason:"current_pair_checked",
    daily:"preserved",monthly:"reconciled"};
  const p=panel(async()=>reply(200,dto({last_attempted:confirmed})));
  await p.click("load");
  assert.match(p.elements["periodic-settings-history"].textContent,/最終確認/);
  const bad=panel(async()=>reply(200,dto({effective_mode:"dry_run",can_dry_run:false,
    last_attempted:confirmed})));
  await bad.click("load");
  assert.equal(bad.elements["periodic-settings-history"].textContent,"");
  assert.match(bad.elements["periodic-settings-status"].textContent,/明示的に再読み込み/);

  let posts=0;
  const cadence=panel(async(url,o)=>{if(o.method==="POST")posts++; return reply(200,dto());});
  await cadence.click("load");
  cadence.elements["periodic-settings-interval"].value="61";
  await cadence.click("save");
  assert.equal(posts,0);
});
test("session failure and lost POST response clear history without retransmit or implicit reload",async()=>{
  let getCount=0, postCount=0;
  const attempted={mode:"dry_run",date_jst:"2026-02-03",admitted_at:"2026-02-03T01:00:00+00:00",
    confirmed_at:null,status:"preview_ready",reason:"pair_planned",daily:"create_if_absent",monthly:"preserve"};
  const p=panel(async(url,o)=>{
    if(url==="/api/v1/periodic/settings" && o.method==="GET"){getCount++;return reply(200,dto({last_attempted:attempted}));}
    if(url.endsWith("operation-session"))return reply(200,session);
    postCount++; throw new Error("lost response");
  });
  await p.click("load");
  assert.notEqual(p.elements["periodic-settings-history"].textContent,"");
  await p.click("save");
  assert.equal(postCount,1);
  assert.equal(getCount,1);
  assert.equal(p.elements["periodic-settings-history"].textContent,"");
  assert.match(p.elements["periodic-settings-status"].textContent,/明示的に再読み込み/);
});
