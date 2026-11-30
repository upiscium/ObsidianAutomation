// Run the served panel's actual click handlers against the disposable Dashboard.
// Only the DOM, tab storage, browser Origin header, and one lost response are simulated.
const assert = require("node:assert/strict");
const vm = require("node:vm");

async function main() {
  const [port, phase, saved] = process.argv.slice(2);
  assert(/^[0-9]{1,5}$/.test(port));
  const origin = "http://127.0.0.1:" + port;
  const options = {redirect:"error", signal:AbortSignal.timeout(5000)};
  const page = await (await fetch(origin + "/", options)).text();
  assert(page.includes('<script defer src="/static/subscription-run-once.js">'));
  const script = await (await fetch(origin + "/static/subscription-run-once.js", options)).text();
  const common = await (await fetch(origin + "/static/note-run-once.js", options)).text();
  const elements = {};
  for (const match of page.matchAll(/id="(subscription-[a-z-]+)"/g)) {
    const actions = {};
    elements[match[1]] = {actions, value:"", textContent:"", addEventListener:(e,f) => actions[e] = f};
  }
  const key = "subscription-run-once-pending";
  const map = new Map(saved ? [[key,saved]] : []);
  const identity = {request_id:"3".repeat(32),target_month:"2025-02"};
  const calls = [];
  const context = {
    document:{getElementById:n => elements[n]},
    sessionStorage:{getItem:k => map.get(k) ?? null, setItem:(k,v) => map.set(k,v), removeItem:k => map.delete(k)},
    AbortSignal,
    async fetch(url, opts) {
      assert(["/api/v1/operation-session", "/api/v1/subscriptions/runs",
              "/api/v1/subscriptions/requests/" + identity.request_id].includes(url));
      const headers = {...opts.headers};
      if (opts.method === "POST") headers.Origin = origin;
      const response = await fetch(origin + url, {...opts, headers});
      calls.push([opts.method, response.status]);
      if (phase === "loss" && opts.method === "POST") {
        await response.arrayBuffer();
        throw Error("lost admission response");
      }
      return response;
    }
  };
  vm.runInNewContext(common,context);
  vm.runInNewContext(script,context);
  assert.equal(calls.length, 0);  // restoring a tab never initiates an effect
  const el = n => elements["subscription-" + n];
  if (phase !== "lookup") {
    el("target-month").value = identity.target_month;
    el("request-id").value = identity.request_id;
    await el("run").actions.click();
  } else {
    assert.equal(el("run").disabled,true);
    assert.equal(el("target-month").value, identity.target_month);
    await el("lookup").actions.click();
  }
  if (phase === "loss") {
    assert.deepEqual(calls, [["GET",200],["POST",202]]);
    assert.match(el("run-status").textContent, /送信結果不明/);
  } else {
    assert.deepEqual(calls, phase === "lookup" ? [["GET",200]] : [["GET",200],["POST",200]]);
    assert.match(el("run-status").textContent, /読み戻し確認.*確認件数: 1/);
  }
  assert.deepEqual(JSON.parse(map.get(key)),identity);
  console.log(map.get(key));
}

main().catch(err => { console.error(err); process.exitCode = 1; });
