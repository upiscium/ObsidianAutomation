"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const fakeDB = require("./core_slot_fixture.cjs");
const code = ["note_run_once","core_request_slot"].map(n => fs.readFileSync(path.join(__dirname,
  "../src/obsidian_automation/webui_design_v1", n + ".js"), "utf8")).join("\n");
const api = indexedDB => { const c = vm.createContext({indexedDB}); vm.runInContext(code,c); return c.CoreRequestSlots; };
const plain = o => JSON.parse(JSON.stringify(o));
const A = {request_id:"a".repeat(32), date_jst:null}, B = {...A,request_id:"b".repeat(32)};
const sub = {request_id:A.request_id,target_month:"2025-02"};

test("two simultaneous opens share a single claim; stale tab cannot clear a new claim", async () => {
  const db = fakeDB(), [a,b] = await Promise.all([api(db).open("recurring"),api(db).open("recurring")]);
  assert.deepEqual(await Promise.all([a.claim(A), b.claim(B)]), [true,false]);
  assert.deepEqual(plain(await b.read()), A);
  const day = {...A,date_jst:"2024-02-29"};
  assert.equal(await b.bind(A, day),true); assert.equal(await a.bind(A, day),true);
  assert.equal(await a.bind(A,{...A,date_jst:"2024-03-01"}),false);
  assert.equal(await a.clear(A),false); assert.equal(await b.clear(day),true);
  assert.equal(await a.claim(B),true); assert.equal(await b.clear(day),false);
  assert.deepEqual(plain(await (await api(db).open("recurring")).read()), B);
  const other = await api(db).open("subscription");
  assert.equal(await other.claim(sub),true);
  assert.equal(await other.bind(sub,{...sub,target_month:"2025-03"}),false);
});
test("malformed rows or unavailable store are never silently cleared", async () => {
  await assert.rejects(api(null).open("other"));
  await assert.rejects(api(null).open("recurring"));
  for (const row of [{feature:"other",value:A},{feature:"recurring",value:{...A,date_jst:"2025-02-29"}},
    {feature:"recurring",value:{...A,request_id:"bad"}},{feature:"recurring",value:{...A,extra:1}},
    {feature:"recurring",value:A,extra:true}]) {
    const rows = new Map([["recurring",row]]);
    const slot = await api(fakeDB(rows)).open("recurring");
    await assert.rejects(slot.read()); await assert.rejects(slot.claim(B));
    assert.equal(rows.get("recurring"),row);
  }
});

test("blocked upgrade and failed transaction cannot return a claim", async () => {
  let req;
  const blocked = api({open:() => (req = {})}).open("subscription");
  req.onblocked(); await assert.rejects(blocked);
  let closed = false;
  req.result = {close(){closed = true;}}; req.onsuccess(); assert.equal(closed,true);
  const db = {objectStoreNames:{length:1,contains:() => true},transaction:() => {
    const tx = {objectStore:() => ({keyPath:"feature",get:() => {
      queueMicrotask(() => tx.onabort()); return {};
    }})};
    return tx;
  }};
  const handle = api({open:() => {const r={result:db}; queueMicrotask(() => r.onsuccess()); return r;}}).open("recurring");
  await assert.rejects((await handle).claim(A));
});
