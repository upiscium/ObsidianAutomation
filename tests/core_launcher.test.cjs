const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const template = fs.readFileSync(path.join(__dirname,"../integrations/core-run-once/launcher.js"),"utf8");
const origin = "http://192.168.1.4:8370";
function host(feature, opts={}) {
  const offered=[], messages=[], prompts=[], store = new Map();
  if (opts.pin !== undefined) store.set("oa596-dashboard-origin", opts.pin);
  const app = {loadLocalStorage:k=>store.get(k), saveLocalStorage:(k,v)=>{if(!opts.deny) store.set(k,v);},
    workspace:{getActiveFile:()=>({basename:opts.active || "Dashboard"})},
    vault:new Proxy({}, {get(){ assert.fail("must not call a local writer or scan the Vault"); }})};
  const module={exports:{}};
  const doc={createElement:tag=>{ assert.equal(tag,"a"); return {}; },
    createDocumentFragment:()=>({append(text,a){offered.push(a);}})};
  vm.runInNewContext(template.replace("'__FEATURE__'",JSON.stringify(feature)),{
    module, document:doc,__subscriptionSyncTargetMonth:opts.forced,
    fetch:()=>assert.fail("no cross-origin API"),requestUrl:()=>assert.fail("no native request")
  });
  const tp={app, obsidian:{Notice:class {constructor(v){messages.push(v);}}},
    system:{async prompt(question, hint){prompts.push({question,hint});
      return question.includes("接続先") ? opts.selectedOrigin : opts.month;}}};
  return {call:(...args)=>module.exports(tp,...args),offered,messages,prompts,store};
}
test("origin is device-local, canonical and fixed before a user-activated link; no request on launch",async()=>{
  for (const pin of ["http://10.0.0.1:8370","http://172.31.255.254:65535","http://127.0.0.1:8301",origin]) {
    const h=host("recurring",{selectedOrigin:pin});
    assert.equal((await h.call()).status,"awaiting_confirmation");
    assert.equal(h.store.get("oa596-dashboard-origin"),pin);
    assert.equal(h.offered[0].href,pin+"/core/recurring");
    assert.equal(h.offered[0].target,"_blank"); assert.equal(h.offered[0].rel,"noopener noreferrer");
    await h.call(); assert.equal(h.prompts.length,1);
  }
  for (const pin of ["http://192.168.001.1:8370","https://10.0.0.1:83","https://outside.example:83",
    "http://user:pass@10.0.0.1:22","http://172.32.0.1:8370",origin+"\n",origin+"/",origin+"?run=1",
    origin+"#id","http://10.256.1.2:8370","http://localhost:8370","http://10.0.0.1:65536",""]) {
    const h=host("recurring",{pin});
    assert.equal((await h.call()).status,"not_submitted"); assert.equal(h.offered.length,0);
    assert.match(h.messages[0],/未送信/); assert.equal(h.prompts.length,0);
  }
  for (const opts of [{selectedOrigin:null},{selectedOrigin:origin,deny:true}]) {
    const h=host("recurring",opts); assert.equal((await h.call()).status,"not_submitted"); assert.equal(h.offered.length,0);
  }
});
test("Sync preserves selected month hints but uses the explicitly confirmed month; automatic calls never navigate",async()=>{
  const h=host("subscription",{pin:origin,active:"2025-2-18",month:"2024-12"});
  assert.equal((await h.call()).status,"awaiting_confirmation");
  assert.equal(h.prompts[0].hint,"2025-02"); assert.equal(h.offered[0].href,origin+"/core/subscriptions#2024-12");
  for (const explicit of ["2025-13", {}, "not a month"]) {
    assert.equal((await h.call(explicit)).status,"not_submitted");
  }
  assert.equal((await h.call(null,{automatic:true})).status,"not_submitted");
  assert.equal(h.offered.length,1);
  for (const month of [null,"0001-01","2025-01/evil","2025-01\n"]) {
    const h=host("subscription",{pin:origin,month,forced:"2025-11",active:"2025-12"});
    assert.equal((await h.call()).status,"not_submitted");
    assert.equal(h.prompts[0].hint,"2025-11"); assert.equal(h.offered.length,0);
  }
});
