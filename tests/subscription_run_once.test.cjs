const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const source = fs.readFileSync(path.join(__dirname, "../src/obsidian_automation/webui_design_v1/subscription_run_once.js"), "utf8");
const common = fs.readFileSync(path.join(__dirname, "../src/obsidian_automation/webui_design_v1/note_run_once.js"), "utf8");
const key = "subscription-run-once-pending";
const identity = {request_id:"a".repeat(32), target_month:"2025-02"};
const token = "1".repeat(112);
const session = {version:1, authority:"preview_only", can_execute:false, csrf_token:token};
const queued = {...identity, status:"queued", posting:"not_attempted", verified_count:0, reason:"accepted"};
const verified = {...identity, status:"confirmed", posting:"posted_verified", verified_count:1, reason:"matching_readback"};
const reply = (status, value) => ({ok:status >= 200 && status < 300, status, json:async () => value});

function panel(fetchImpl, map = new Map(), denyStorage = false) {
  const elements = {};
  for (const n of ["target-month","request-id","visible-id","generate-id","run","lookup","new-operation","run-status"]) {
    const handlers = {};
    elements[n] = {value:"", textContent:"", disabled:false, handlers, addEventListener:(e, f) => handlers[e] = f};
  }
  const context = {
    document:{getElementById:id => elements[id.replace("subscription-", "")]},
    sessionStorage:{getItem:k => map.get(k) ?? null, removeItem:k => map.delete(k),
      setItem:(k,v) => { if (denyStorage) throw Error("unavailable"); map.set(k,v); }},
    crypto:{getRandomValues:bytes => bytes.fill(0x11)}, fetch:fetchImpl, AbortSignal
  };
  vm.runInNewContext(common, context);
  vm.runInNewContext(source, context);
  return {el:elements, click:n => elements[n].handlers.click(), fill:() => {
    elements["target-month"].value = identity.target_month; elements["request-id"].value = identity.request_id;
  }};
}

test("explicit month, one POST even with two concurrent clicks; admission is not verification", async () => {
  const calls = [];
  const p = panel(async (url, opts) => {
    calls.push([url, opts]);
    return opts.method === "GET" ? reply(200,session) : reply(202,{decision:"accepted", receipt:queued});
  });
  assert.equal(calls.length, 0);
  p.fill();
  await Promise.all([p.click("run"), p.click("run")]);
  assert.deepEqual(calls.map(([url,o]) => [url,o.method]), [
    ["/api/v1/operation-session","GET"], ["/api/v1/subscriptions/runs","POST"]]);
  assert.deepEqual(JSON.parse(calls[1][1].body), identity);
  assert.equal(calls[1][1].headers["X-Obsidian-CSRF"], token);
  for (const [,o] of calls) {
    assert.deepEqual([o.credentials,o.cache,o.redirect], ["same-origin","no-store","error"]);
  }
  assert.match(p.el["run-status"].textContent, /受付は計上成功ではありません/);
  assert.equal(p.el["new-operation"].disabled, true);
});

test("response lost after dispatch: reload restores original ID and month; only explicit GET follows", async () => {
  const map = new Map(), methods = [];
  const p = panel(async (_,o) => {
    methods.push(o.method);
    if (o.method === "GET") return reply(200,session);
    assert.deepEqual(JSON.parse(map.get(key)), identity); throw Error("lost");
  }, map);
  p.fill(); await p.click("run");
  let next = reply(404, {});
  const r = panel(async (url,o) => {
    methods.push(o.method);
    assert.equal(url, "/api/v1/subscriptions/requests/" + identity.request_id);
    return next;
  }, map);
  assert.equal(r.el["request-id"].value, identity.request_id);
  assert.equal(r.el["target-month"].disabled, true);
  await r.click("run"); await r.click("lookup");
  assert.match(r.el["run-status"].textContent, /未適用の証明ではありません/);
  await r.click("new-operation"); assert.equal(r.el.run.disabled, true);
  next = reply(200,verified); await r.click("lookup");
  assert.equal(r.el["new-operation"].disabled, false);
  assert.match(r.el["run-status"].textContent, /読み戻し確認/);
  await r.click("new-operation");
  assert.equal(map.has(key), false); assert.equal(r.el["request-id"].value, "");
  assert.deepEqual(methods, ["GET","POST","GET","GET"]);
});

for (const [name, patch] of [["foreign id",{request_id:"b".repeat(32)}], ["other month",{target_month:"2024-01"}],
  ["wrong reason",{reason:"no_unposted_entries"}], ["zero verified", {verified_count:0}], ["not terminal",{status:"running"}]]) {
  test("refuses contradictory or unrelated receipt: " + name, async () => {
    const p = panel(async () => reply(200,{...verified,...patch}), new Map([[key,JSON.stringify(identity)]]));
    await p.click("lookup");
    assert.match(p.el["run-status"].textContent, /検証できません/);
    assert.equal(p.el["new-operation"].disabled, true);
  });
}

test("interrupted is not failure-before-write and must not invite retry with a fresh ID", async () => {
  const p = panel(async () => reply(200,{...identity,status:"interrupted",posting:"unconfirmed",verified_count:0,reason:"interrupted"}));
  p.fill(); await p.click("lookup");
  assert.match(p.el["run-status"].textContent, /結果未確認/);
  assert.equal(p.el["new-operation"].disabled, true);
  assert.equal(p.el.run.disabled, true);
});

test("unavailable storage prevents POST, but an entered ID can still be looked up", async () => {
  const calls = [];
  const p = panel(async (url,o) => { calls.push(o.method); return reply(200,verified); }, new Map(), true);
  p.fill(); await p.click("run");
  assert.equal(p.el.run.disabled, true); assert.deepEqual(calls, []);
  await p.click("lookup");
  assert.deepEqual(calls, ["GET"]);
});

test("invalid month cannot be sent; crypto ID generation alone makes no request", async () => {
  let n = 0;
  const p = panel(async () => { n++; throw Error(); });
  p.fill(); p.el["target-month"].value = "0000-01"; await p.click("run");
  await p.click("generate-id");
  assert.equal(n, 0); assert.equal(p.el["request-id"].value, "11".repeat(16));
});
