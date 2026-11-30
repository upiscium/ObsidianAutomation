// Real served HTML/assets, loopback HTTP and private DAV. DOM, Origin and tab loss are simulated.
const assert = require("node:assert/strict"), vm = require("node:vm");
async function main() {
  const [feature, port, phase, saved] = process.argv.slice(2);
  assert(["recurring","periodic"].includes(feature));
  assert(/^[0-9]{1,5}$/.test(port) && ["loss","in-flight","lookup","submit-again"].includes(phase));
  const origin = "http://127.0.0.1:"+port, opts = {redirect:"error", signal:AbortSignal.timeout(5000)};
  const page = await (await fetch(origin+"/",opts)).text();
  const assets = Array.from(page.matchAll(/<script defer src="(\/static\/(?:note|recurring|periodic)-run-once\.js)">/g), m => m[1]);
  assert.deepEqual(assets, ["/static/note-run-once.js",`/static/${feature}-run-once.js`]);
  const elements = {};
  for (const match of page.matchAll(/id="((?:recurring|periodic)-[a-z-]+)"/g)) {
    const actions = {};
    elements[match[1]] = {actions, value:"", textContent:"", disabled:false, addEventListener:(e,f) => actions[e]=f};
  }
  const key = feature+"-run-once-pending", request_id = "3".repeat(32), calls = [], map = new Map(saved ? [[key,saved]] : []);
  const context = {
    document:{getElementById:n => elements[n]},
    sessionStorage:{getItem:k => map.get(k) ?? null, setItem:(k,v) => map.set(k,v), removeItem:k => map.delete(k)},
    AbortSignal, async fetch(url,o) {
      assert(["/api/v1/operation-session",`/api/v1/${feature}/runs`,`/api/v1/${feature}/requests/${request_id}`].includes(url));
      const headers = {...o.headers};
      if (o.method === "POST") {
        headers.Origin = origin;
        assert.deepEqual(JSON.parse(o.body), {request_id});
      }
      const response = await fetch(origin+url,{...o,headers});
      calls.push([o.method,response.status]);
      if (phase === "loss" && o.method === "POST") { await response.arrayBuffer(); throw Error("lost admission response"); }
      return response;
    }
  };
  for (const asset of assets) {
    const res = await fetch(origin+asset,opts);
    assert.equal(res.status,200);
    vm.runInNewContext(await res.text(),context);
  }
  assert.deepEqual(calls,[]);
  const el = n => elements[feature+"-"+n];
  if (phase === "lookup") {
    assert.equal(el("run").disabled,true); assert.equal(el("request-id").value,request_id);
    await el("lookup").actions.click();
  } else {
    el("request-id").value = request_id; await el("run").actions.click();
  }
  if (phase === "loss") {
    assert.deepEqual(calls,[["GET",200],["POST",202]]);
    assert.match(el("run-status").textContent,/送信結果不明/);
  } else {
    assert.deepEqual(calls, phase === "lookup" ? [["GET",200]] : [["GET",200],["POST",200]]);
    const complete = feature === "recurring" ? /対象日の確認完了.*新規作成を確認: 1/ : /両方を確認.*日次: 新規作成を確認 · 月次: 新規作成を確認/;
    assert.match(el("run-status").textContent, phase === "in-flight" ? /実行中.*作成成功ではありません/ : complete);
  }
  assert.deepEqual(JSON.parse(map.get(key)), {request_id,date_jst:phase === "loss" ? null : "2024-02-29"});
  console.log(map.get(key));
}
main().catch(e => { console.error(e); process.exitCode = 1; });
