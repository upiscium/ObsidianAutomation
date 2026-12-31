/* look/confirm.js: OK resolves true; cancel and Esc resolve false; the box never stays behind. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const code = fs.readFileSync(path.join(__dirname, "../src/obsidian_automation/look/confirm.js"), "utf8");

function mount() {
  const body = [];
  class Node {
    constructor(tag) { this.tag = tag; this.children = []; this.on = {}; this.returnValue = ""; }
    setAttribute() {}
    append(...nodes) { this.children.push(...nodes); if (this === page) body.push(...nodes); }
    addEventListener(name, run) { this.on[name] = run; }
    showModal() { this.open = true; }
    close(value) { if (value !== undefined) this.returnValue = value; this.open = false; this.on.close(); }
    remove() { body.splice(body.indexOf(this), 1); }
  }
  const page = new Node("body");
  const context = vm.createContext({document: {createElement: (tag) => new Node(tag), body: page}});
  vm.runInContext(code, context);
  return {ask: context.askInPage, body};
}

for (const [name, answer, expected] of [
  ["OK", (box) => box.children[1].children[0].on.click(), true],
  ["cancel", (box) => box.children[1].children[1].on.click(), false],
  ["Esc", (box) => box.close(), false]
]) {
  test(`${name} answers ${expected}`, async () => {
    const {ask, body} = mount();
    const asked = ask("続けますか。");
    assert.equal(body[0].open, true);
    assert.equal(body[0].children[0].textContent, "続けますか。");
    answer(body[0]);
    assert.equal(await asked, expected);
    assert.equal(body.length, 0);
  });
}
