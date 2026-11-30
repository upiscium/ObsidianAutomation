// The actual served dry-run button and its CSRF requests. Browser Origin and DOM alone are simulated.
const assert = require("node:assert/strict"), vm = require("node:vm");
async function main() {
  const port = process.argv[2];
  assert(/^[0-9]{1,5}$/.test(port));
  const origin = "http://127.0.0.1:" + port;
  const local = {redirect:"error",signal:AbortSignal.timeout(5000)};
  const page = await (await fetch(origin+"/",local)).text();
  assert.equal(page.split('src="/static/periodic-preview.js"').length,2);
  assert(!page.includes("/static/note-run-once.js") && !page.includes('id="periodic-run"'));
  const elements = {};
  for (const name of ["periodic-preview-run","periodic-preview-status"]) {
    assert(page.includes(`id="${name}"`));
    elements[name] = {addEventListener(event,handler){this[event]=handler;},disabled:true,textContent:""};
  }
  const asset = await fetch(origin+"/static/periodic-preview.js",local);
  assert.equal(asset.status,200);
  const calls=[];
  vm.runInNewContext(await asset.text(),{document:{getElementById:id=>elements[id]},AbortSignal,
    async fetch(path,o) {
      assert(["/api/v1/operation-session","/api/v1/periodic/previews"].includes(path));
      const headers={...o.headers};
      if(o.method==="POST") { assert.equal(o.body,"{}"); headers.Origin=origin; }
      const r=await fetch(origin+path,{...o,headers});
      calls.push([path,o.method,r.status]);
      return r;
    }});
  assert.deepEqual(calls,[]);
  await elements["periodic-preview-run"].click();
  assert.deepEqual(calls,[["/api/v1/operation-session","GET",200],["/api/v1/periodic/previews","POST",200]]);
  assert.match(elements["periodic-preview-status"].textContent,/日次: 未存在のため作成候補.*月次: 未存在のため作成候補/);
}
main().catch(e=>{console.error(e);process.exitCode=1;});
