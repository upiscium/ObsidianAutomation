// Installed in the *source/test* profile. Do not test the retired writer as evidence for this launcher.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
const root = "98-System/";
const manifest = JSON.parse(readFileSync(root+"99-dev/setup/automation-manifest.json")).templater.manual_run_once;
const origin = "http://127.0.0.1:8370";
for (const [name, feature, target] of [
  ["generate_recurring_tasks","recurring","/core/recurring"],
  ["sync_subscriptions","subscription","/core/subscriptions"],
]) {
  if (!Object.hasOwn(manifest, feature)) continue; // unselected local entry has its original writer suite
  test("manual server handoff, without Vault or transport: " + name, async () => {
    assert.equal(manifest[feature], target);
    const source = readFileSync(root+"01-script/"+name+".js","utf8");
    const anchors = [], notices = [];
    const document = {createElement:tag=>{ assert.equal(tag,"a"); return {}; },
      createDocumentFragment:()=>({append:(text,anchor)=>{anchors.push(anchor);}})};
    const mod = {exports:{}};
    new Function("module","document",source)(mod,document);
    const tp = {app:{loadLocalStorage:()=>origin,saveLocalStorage(){assert.fail("already pinned");}},
      obsidian:{Notice:class {constructor(n){notices.push(n);}}},
      system:{prompt:async (_q,suggestion)=>{ assert.equal(suggestion,"2025-08"); return "2025-08"; }}};
    assert.equal((await mod.exports(tp,null,{automatic:true,silent:true})).status,"not_submitted");
    assert.equal(anchors.length,0);
    assert.equal((await mod.exports(tp, feature === "subscription" ? "2025-8" : null)).status,"awaiting_confirmation");
    assert.equal(anchors.length,1); assert.equal(notices.length,1);
    assert.equal(anchors[0].href,origin+target+(feature === "subscription" ? "#2025-08" : ""));
    assert.equal(anchors[0].rel,"noopener noreferrer");
  });
}
