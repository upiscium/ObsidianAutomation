const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const scripts = ["note_run_once","recurring_run_once"].map(n =>
  fs.readFileSync(path.join(__dirname, "../src/obsidian_automation/webui_design_v1", n + ".js"), "utf8"));
const key = "recurring-run-once-pending", rid = "a".repeat(32), day = "2024-02-29", token = "1".repeat(112);
const marker = date_jst => ({request_id:rid, date_jst});
const session = {version:1, authority:"preview_only", can_execute:false, csrf_token:token};
const queued = {...marker(day), status:"queued", reason:"accepted", planned:null, preserved:null, created:null, reconciled:null};
const complete = {...queued, status:"complete", reason:"current_occurrences_checked", planned:1, preserved:0, created:1, reconciled:0};
const reply = (status, value) => ({status, json:async () => value});

function panel(fetch, map = new Map(), denyStorage = false) {
  const el = {};
  for (const n of ["request-id","visible-id","generate-id","run-status","run","lookup","new-operation"]) {
    const handlers = {};
    el[n] = {value:"", textContent:"", disabled:false, handlers, addEventListener:(e,f) => handlers[e] = f};
  }
  const context = {
    document:{getElementById:n => el[n.replace("recurring-","")]}, fetch, AbortSignal,
    sessionStorage:{getItem:k => map.get(k) ?? null, removeItem:k => map.delete(k),
      setItem:(k,v) => { if (denyStorage) throw Error(); map.set(k,v); }},
    crypto:{getRandomValues:bytes => bytes.fill(1)}
  };
  for (const script of scripts) vm.runInNewContext(script,context);
  return {el, click:n => el[n].handlers.click(), text:() => el["run-status"].textContent};
}

test("bind the server date without putting it in the request; no second admission while busy", async () => {
  const calls = [], map = new Map();
  let signal, finish;
  const atPost = new Promise(resolve => { signal = resolve; });
  const p = panel(async (url,o) => {
    calls.push([url,o]);
    if (o.method === "GET") return reply(200,session);
    assert.deepEqual(JSON.parse(map.get(key)), marker(null));
    signal();
    return new Promise(resolve => { finish = () => resolve(reply(202,{decision:"accepted", receipt:queued})); });
  }, map);
  p.el["request-id"].value = rid;
  const first = p.click("run");
  await atPost;
  await p.click("run"); await p.click("lookup"); await p.click("new-operation");
  assert.equal(p.el["lookup"].disabled, true);
  finish(); await first;
  assert.deepEqual(calls.map(([u,o]) => [u,o.method]), [["/api/v1/operation-session","GET"],["/api/v1/recurring/runs","POST"]]);
  const opts = calls[1][1];
  assert.deepEqual(JSON.parse(opts.body), {request_id:rid});
  assert.equal(opts.headers["X-Obsidian-CSRF"], token);
  assert.deepEqual([opts.credentials,opts.redirect,opts.cache], ["same-origin","error","no-store"]);
  assert.match(p.text(), /受付済み.*作成成功ではありません/);
  assert.deepEqual(JSON.parse(map.get(key)), marker(day));
  assert.equal(p.el["new-operation"].disabled, true);
});

test("lost admission and reload use only explicit GET; a later date cannot replace the first receipt", async () => {
  const map = new Map(), seen = [];
  const p = panel(async (_,o) => { if (o.method === "GET") return reply(200,session); throw Error("lost"); }, map);
  p.el["request-id"].value = rid; await p.click("run");
  assert.match(p.text(), /送信結果不明/);
  assert.deepEqual(JSON.parse(map.get(key)), marker(null));
  let next = reply(404,{});
  const client = async (url,o) => { seen.push([url,o.method]); return next; };
  let restored = panel(client,map);
  assert.equal(restored.el["request-id"].value, rid);
  await restored.click("run"); assert.deepEqual(seen,[]);
  await restored.click("lookup"); assert.match(restored.text(), /未適用の証明ではありません/);
  next = reply(200,complete); await restored.click("lookup");
  assert.match(restored.text(), /対象日の確認完了.*新規作成を確認: 1/);
  restored = panel(client,map); next = reply(200,{...complete, date_jst:"2024-03-01"});
  await restored.click("lookup");
  assert.match(restored.text(), /検証できません/);
  assert.deepEqual(JSON.parse(map.get(key)), marker(day));
  assert.equal(restored.el["new-operation"].disabled, true);
  assert.deepEqual(seen, Array(3).fill(["/api/v1/recurring/requests/"+rid,"GET"]));
});

for (const [name, patch] of [
  ["different ID", {request_id:"b".repeat(32)}], ["invalid leap date", {date_jst:"2025-02-29"}],
  ["private detail", {uid:"private"}], ["inexact completion", {planned:2}], ["fallback reason", {reason:"recurring_batch_not_confirmed"}],
  ["non-integer", {created:true}], ["over dispatch budget", {planned:9, created:5, reconciled:4}],
  ["evidence while running", {status:"running", reason:"checking"}],
  ["recovery claiming a create", {status:"recovery_only", reason:"pending_intents_reconciled", planned:null, reconciled:1}]
]) {
  test("does not publish contradictory receipt: "+name, async () => {
    const map = new Map([[key,JSON.stringify(marker(null))]]);
    const p = panel(async () => reply(200,{...complete,...patch}), map);
    await p.click("lookup");
    assert.match(p.text(), /検証できません/);
    assert.deepEqual(JSON.parse(map.get(key)), marker(null));
    assert.equal(p.el["new-operation"].disabled,true);
  });
}

for (const [receipt, expected, canNew] of [
  [{...queued, status:"interrupted", reason:"interrupted"}, /中断（結果未確認）.*再送せず/, false],
  [{...complete, status:"recovery_only", reason:"pending_intents_reconciled", planned:null, created:0, reconciled:1},
    /過去の作成記録を照合.*対象日の一括実行は未確認.*照合: 1/, true],
  [{...complete, status:"limited", reason:"current_work_remaining", planned:4}, /未完了.*新規作成を確認: 1/, true],
  [{...complete, status:"blocked", reason:"inventory_provider_unverified", planned:null, created:0}, /接続先の条件が未検証/, true],
  [{...complete, status:"unconfirmed", reason:"recurring_result_unverified", planned:null, created:0}, /結果未確認.*再送せず/, false],
]) {
  test("replayed receipt displays historical "+receipt.status+" without a second effect", async () => {
    const tab = new Map([["subscription-run-once-pending", "unrelated"]]), methods = [];
    const p = panel(async (_,o) => {
      methods.push(o.method);
      return o.method === "GET" ? reply(200,session) : reply(200,{decision:"replayed", receipt});
    },tab);
    p.el["request-id"].value = rid; await p.click("run");
    assert.match(p.text(),expected);
    assert.equal(p.el["new-operation"].disabled,!canNew);
    assert.equal(tab.get("subscription-run-once-pending"),"unrelated");
    assert.deepEqual(methods,["GET","POST"]);
  });
}

test("unavailable tab storage permits lookup but never POST", async () => {
  const calls = [], p = panel(async (url,o) => { calls.push(o.method); return reply(200,complete); },new Map(),true);
  p.el["request-id"].value = rid; await p.click("run");
  assert.deepEqual(calls,[]);
  await p.click("lookup");
  assert.deepEqual(calls,["GET"]); assert.equal(p.el.run.disabled,true);
});
