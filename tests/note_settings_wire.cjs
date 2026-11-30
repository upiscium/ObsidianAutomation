// Real served fragment + script + HTTP. Only DOM and browser-supplied Origin are simulated.
const assert = require("node:assert/strict"), vm = require("node:vm");

async function main() {
  const [feature, port, action, anchor, interval] = process.argv.slice(2);
  assert(["periodic","recurring","subscription"].includes(feature));
  assert(/^\d{1,5}$/.test(port) && ["read", "off", "dry_run", "on", "lose-dry-run"].includes(action));
  const origin = "http://127.0.0.1:" + port, route = `/api/v1/${feature === "subscription" ? "subscriptions" : feature}/settings`;
  const local = {signal:AbortSignal.timeout(5000), redirect:"error"};
  const page = await (await fetch(origin + "/", local)).text();
  const marker = `src="/static/${feature}-settings.js"`, common = 'src="/static/note-schedule-settings.js"';
  assert.equal(page.split(marker).length, 2);
  assert.equal(page.split(common).length, 2);
  assert(page.indexOf(common) < page.indexOf(marker));
  assert(page.indexOf('id="manager-global-content"') < page.indexOf(marker));
  assert(!page.includes("/static/note-run-once.js") && !page.includes("/static/periodic-preview.js"));
  const scripts = [];
  for (const name of ["note-schedule", feature]) {
    const asset = await fetch(origin + `/static/${name}-settings.js`, local);
    assert.equal(asset.status, 200);
    scripts.push(await asset.text());
  }
  const elements = {}, options = {};
  for (const mode of ["off", "dry_run", "on"]) options[`option[value="${mode}"]`] = {disabled:false};
  for (const name of ["load", "save", "status", "history", "mode", "interval", "anchor"]) {
    assert(page.includes(`id="${feature}-settings-${name}"`));
    elements[name] = {disabled:true, textContent:"", value:"", querySelector:key=>options[key],
      addEventListener:(event, handler)=>{elements[name][event] = handler;}};
  }
  const calls = [];
  let view;
  vm.runInNewContext(scripts.join("\n"), {AbortSignal,
    document:{getElementById:id=>elements[id.replace(feature+"-settings-", "")]},
    async fetch(path, req) {
      assert(path === route || path === "/api/v1/operation-session");
      assert.equal(req.mode, "same-origin"); assert.equal(req.redirect, "error");
      const hdr = {...req.headers};
      if (req.method === "POST") {
        assert.equal(path, route);
        assert.deepEqual(Object.keys(JSON.parse(req.body)).sort(), ["anchor_local_time", "interval_seconds", "mode", "revision"]);
        hdr.Origin = origin;
      }
      const resp = await fetch(origin + path, {...req, headers:hdr});
      calls.push([path, req.method, resp.status]);
      if (path === route && resp.status === 200) view = await resp.clone().json();
      if (action === "lose-dry-run" && req.method === "POST") throw new Error("simulated lost response");
      return resp;
    }});
  assert.deepEqual(calls, []);
  await elements.load.click();
  assert.deepEqual(calls, [[route, "GET", 200]]);
  assert(!elements.save.disabled);
  if (action !== "read") {
    elements.mode.value = action === "lose-dry-run" ? "dry_run" : action;
    if (anchor) elements.anchor.value = anchor;
    if (interval) elements.interval.value = interval;
    await elements.save.click();
    assert.deepEqual(calls, [[route, "GET", 200], ["/api/v1/operation-session", "GET", 200], [route, "POST", 200]]);
    if (action === "lose-dry-run") {
      assert(elements.save.disabled && !elements.load.disabled);
      assert.match(elements.status.textContent, /明示的に再読み込み/);
      await elements.save.click(); // not permission to resend, even if called directly
      assert.equal(calls.length, 3);
      await elements.load.click();
      assert.deepEqual(calls[3], [route, "GET", 200]);
      assert.equal(view.mode, "dry_run");
    }
  }
  assert.match(elements.status.textContent, /保存済み/);
  console.log(JSON.stringify({view, history:elements.history.textContent, status:elements.status.textContent}));
}
main().catch(e=>{console.error(e); process.exitCode=1;});
