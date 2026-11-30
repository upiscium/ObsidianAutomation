const test=require("node:test"), assert=require("node:assert/strict"), fs=require("node:fs"), path=require("node:path"), vm=require("node:vm");
const dir=path.join(__dirname,"../src/obsidian_automation/webui_design_v1");
const shared=fs.readFileSync(path.join(dir,"note_schedule_settings.js"),"utf8");
const feature=fs.readFileSync(path.join(dir,"subscription_settings.js"),"utf8");
const at="2026-02-03T01:00:00+00:00";
const preview={mode:"dry_run",date_jst:"2026-02-03",target_month:"2026-02",admitted_at:at,confirmed_at:null,
  status:"preview_ready",reason:"current_month_planned",monthly:null,posting:null,verified_count:null,
  monthly_action:"preserve",planned_count:2};
function validators() {
  let mount;
  const context=vm.createContext({});
  vm.runInContext(shared,context);
  context.NoteScheduleSettings={...context.NoteScheduleSettings,mount(...args){mount=args;}};
  vm.runInContext(feature,context);
  return mount.slice(1);
}
test("shared and subscription scripts mount a strict safe receipt contract",()=>{
  const [valid,describe]=validators();
  assert.equal(valid(preview,false),true);
  assert.match(describe(preview),/候補 2 件.*書込なし/);
  for (const bad of [{...preview,target_month:"2026-03"},{...preview,reason:"private"},
    {...preview,mode:"on"},{...preview,planned_count:513},{...preview,secret:"value"}])
    assert.equal(valid(bad,false),false);
});
test("blocked previews hide dynamic details and require null outcomes",()=>{
  const [valid,describe]=validators();
  const r={...preview,status:"preview_blocked",reason:"missing_fx_quote",planned_count:null,monthly_action:null};
  assert.equal(valid(r,false),true); assert.match(describe(r),/試算できませんでした/);
  assert.match(describe(r),/missing_fx_quote/);  // only a known fixed reason
  assert.equal(valid({...r,monthly:0},false),false);
  assert.equal(valid({...r,reason:"account-secret"},false),false);
});
test("confirmation distinguishes posted work from reconciliation and previews",()=>{
  const [valid,describe]=validators();
  const complete={...preview,mode:"on",confirmed_at:at,status:"confirmed",reason:"matching_readback",monthly:"preserved",
    posting:"posted_verified",verified_count:2,monthly_action:null,planned_count:null};
  assert.equal(valid(complete,true),true); assert.match(describe(complete),/計上確認 2 件/);
  assert.equal(valid({...complete,posting:"unchanged",reason:"no_unposted_entries",verified_count:0},true),true);
  assert.equal(valid({...complete,posting:"pending"},true),false);
  const recovered={...complete,reason:"matching_expense_lines",monthly:"not_attempted",posting:"reconciled"};
  assert.equal(valid(recovered,true),true); assert.match(describe(recovered),/今回の新規計上とは限りません/);
  assert.equal(valid({...recovered,reason:"fresh_plan_required"},true),false);
  assert.equal(valid(preview,true),false);
});
test("feature has no eager network activity or retry mechanism",()=>{
  assert.doesNotMatch(feature,/\bfetch\s*\(/);
  assert.doesNotMatch(feature,/\bPOST\b/);
});
