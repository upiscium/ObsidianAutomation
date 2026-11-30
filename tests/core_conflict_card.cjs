// Real served HTML, JS and status endpoint. Only the small DOM surface is simulated.
const assert = require("node:assert/strict");
const vm = require("node:vm");

async function main() {
  const port = process.argv[2];
  assert(/^\d{1,5}$/.test(port));
  const origin = "http://127.0.0.1:" + port;
  const get = path => fetch(origin + path, {signal: AbortSignal.timeout(3500), redirect: "error"});
  const page = await (await get("/")).text();
  assert(page.includes('src="/static/app.js"'));
  const script = await (await get("/static/app.js")).text();
  const elements = new Map(), reads = [];
  let done;
  const rendered = new Promise(resolve => { done = resolve; });
  class Element {
    children = []; dataset = {}; textContent = "";
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
    setAttribute() {}
    addEventListener() {}
    set disabled(v) { if (this === elements.get("refresh") && v === false) done(); }
  }
  const document = {
    createElement: () => new Element(),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    }
  };
  vm.runInNewContext(script, {document, fetch: (path, opts) => {
    assert(["/api/v1/status", "/api/v1/operator-ready"].includes(path));
    assert(!opts.method || opts.method === "GET");
    reads.push(path);
    return get(path);
  }});
  await rendered;
  assert.deepEqual(reads, ["/api/v1/status", "/api/v1/operator-ready"]);
  const cards = elements.get("services").children;
  assert.equal(cards.length, 1);
  console.log(JSON.stringify(cards[0].children.map(row => row.textContent).filter(Boolean)));
}
main().catch(e => { console.error(e); process.exitCode = 1; });
