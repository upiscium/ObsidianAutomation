const test=require("node:test"), assert=require("node:assert/strict"), fs=require("node:fs"), path=require("node:path"), vm=require("node:vm");
const dir=path.join(__dirname,"../src/obsidian_automation/webui_design_v1");
const script=["note_schedule_settings","recurring_settings"].map(n=>fs.readFileSync(path.join(dir,n+".js"),"utf8")).join("\n");
const at="2026-02-03T01:00:00+00:00";
const trial={mode:"dry_run",date_jst:"2026-02-03",admitted_at:at,confirmed_at:null,status:"preview_ready",reason:"current_occurrences_planned",
  planned:null,preserved:null,created:null,reconciled:null,candidates:2,existing:1};
const recovery={...trial,mode:"on",confirmed_at:at,status:"recovery_only",reason:"pending_intents_reconciled",
  planned:null,preserved:0,created:0,reconciled:1,candidates:null,existing:null};
const dto={version:1,feature:"recurring",timezone:"Asia/Tokyo",revision:"a".repeat(64),mode:"off",effective_mode:"off",source_state:"available",
  can_dry_run:true,can_enable_on:true,anchor_local_time:"04:00",interval_seconds:60,next_due_at:null,last_attempted:trial,last_verified:recovery};
function panel(fetch) {
  const els={};
  for (const k of ["load","save","mode","anchor","interval","status","history"])
    els[k]={disabled:false,value:"",textContent:"",querySelector:()=>null,addEventListener(event,handler){this[event]=handler;}};
  vm.runInNewContext(script,{document:{getElementById:id=>els[id.replace(/^recurring-settings-/,"")]},fetch,AbortSignal});
  return els;
}
const ok = data=>({status:200,json:async()=>data});
test("scheduled candidates and verified past intents are not current batch effects",async()=>{
  const p=panel(async()=>ok(dto));
  await p.load.click();
  assert.equal(p.save.disabled,false);
  assert.match(p.history.textContent,/作成候補 2 件、既存 Task 1 件（書込なし）/);
  assert.match(p.history.textContent,/過去の intent 1 件を照合（当日バッチの完了ではありません）/);
});
test("nonterminal partial outcomes are attempts only; unknown, contradictory or private data hidden",async()=>{
  const partial={...recovery,status:"limited",reason:"current_work_remaining",confirmed_at:null,planned:9,preserved:0,created:8,reconciled:0};
  const p=panel(async()=>ok({...dto,last_attempted:partial}));
  await p.load.click(); assert.match(p.history.textContent,/作成確認 8/);
  for (const value of [{last_verified:partial},{last_verified:trial},{last_attempted:{...trial,created:0}},
    {last_attempted:{...trial,candidates:2048}},{last_attempted:{...trial,reason:"secret"}},
    {last_verified:{...recovery,planned:1}},{last_attempted:{...partial,status:"complete",confirmed_at:at}}]) {
    const bad=panel(async()=>ok({...dto,...value}));
    await bad.load.click(); assert.equal(bad.save.disabled,true); assert.equal(bad.history.textContent,"");
  }
});
test("fixed settings POST is never retried on busy or lost response",async()=>{
  for (const lost of [false,true]) {
    const calls=[], p=panel(async(url,o)=>{
      calls.push([url,o.method]);
      if (url.endsWith("operation-session")) return ok({version:1,can_execute:false,csrf_token:"1".repeat(112)});
      if (o.method==="POST") { if(lost) throw Error(); return {status:409}; }
      return ok(dto);
    });
    assert.equal(calls.length,0); await p.load.click(); p.mode.value="dry_run";
    await Promise.all([p.save.click(),p.save.click()]); await p.save.click();
    assert.deepEqual(calls,[["/api/v1/recurring/settings","GET"],["/api/v1/operation-session","GET"],["/api/v1/recurring/settings","POST"]]);
    assert.equal(p.history.textContent,""); assert.match(p.status.textContent,/明示的に再読み込み/);
  }
});
