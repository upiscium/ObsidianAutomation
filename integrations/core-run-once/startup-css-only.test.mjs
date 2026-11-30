import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { createRequire } from "node:module";
import {runInNewContext} from "node:vm";

// Executed in the disposable *patched* checkout by the all-three profile.
const root = process.cwd();
const read = file => fs.readFileSync(path.join(root, file), "utf8");
const manifest = JSON.parse(read("98-System/99-dev/setup/automation-manifest.json"));
const startup = manifest.templater.startup_configuration.profiles;
const require = createRequire(import.meta.url);
const style = require(path.join(root, "98-System/01-script/sync_core_style.js"));
const dec = new TextDecoder();
const enc = text => new TextEncoder().encode(text).buffer;
const clone = value => value.slice(0);
const parent = file => file.slice(0, file.lastIndexOf("/"));

class Adapter {
  constructor(configDir) {
    this.configDir = configDir;
    this.files = new Map([[`${configDir}/appearance.json`, enc(JSON.stringify({
      theme: "private-theme", cssTheme: "private-css", accentColor: "#123456",
      enabledCssSnippets: ["private-snippet", ...style.LEGACY_SNIPPETS],
      privateKey: { keep: true },
    }))]]);
    this.dirs = new Set([configDir, "98-System", "98-System/90-config",
      "98-System/90-config/styles"]);
    this.enabled = new Set(["private-snippet", ...style.LEGACY_SNIPPETS]);
    this.log = [];
    for (const item of style.STYLE_FILES) {
      this.files.set(item.sourcePath, enc(read(item.sourcePath)));
    }
  }
  async stat(p) {
    this.log.push(["stat", p]);
    return this.files.has(p) ? { type: "file", size: this.files.get(p).byteLength }
      : this.dirs.has(p) ? { type: "folder", size: 0 } : null;
  }
  async readBinary(p) {
    this.log.push(["read", p]);
    if (!this.files.has(p)) throw Error(`missing: ${p}`);
    return clone(this.files.get(p));
  }
  async mkdir(p) {
    this.log.push(["mkdir", p]);
    assert.ok(this.dirs.has(parent(p)));
    this.dirs.add(p);
  }
  async writeBinary(p, bytes) {
    this.log.push(["write", p]);
    assert.ok(this.dirs.has(parent(p)));
    this.files.set(p, clone(bytes));
  }
}

const styleScript = manifest.style_distribution.installer_script;
const mutations = adapter => adapter.log.filter(([op]) => op === "write" || op === "mkdir");

async function startupRun(paths, configDir, isMobile, adapter) {
  const scripts = [], lookedUp = [], errors = [], noteWrites = [], network = [], notices = [], toggles = [];
  function deny(log, action) { return () => { log.push(action); throw Error(`unexpected ${action}`); }; }
  class Notice { constructor(text) { assert.equal(typeof text,"string"); notices.push(text); } }
  const vault = {
    adapter, configDir,
    getAbstractFileByPath(p) {
      lookedUp.push(p);
      if (p !== styleScript) throw Error("unexpected mobile Startup script: "+p);
      return {path:p, extension:"js"};
    },
    async read(f) { scripts.push(f.path); assert.equal(f.path,styleScript); return read(f.path); },
    create:deny(noteWrites,"create"), modify:deny(noteWrites,"modify"), process:deny(noteWrites,"process"),
    createFolder:deny(noteWrites,"createFolder"),
  };
  const app = {vault, customCss:{enabledSnippets:adapter.enabled, setCssEnabledStatus(name,on) {
    toggles.push([name,on]); if (on) adapter.enabled.add(name); else adapter.enabled.delete(name);
  }}};
  const user = isMobile ? undefined : new Proxy({}, {get(_, name) { return async tp => {
    const p = `98-System/01-script/${String(name)}.js`;
    scripts.push(p); assert.equal(p,styleScript);
    return style(tp);
  }; }});
  const tp = {app, user, obsidian:{Platform:{isMobile}, Notice}, file:{create_new:deny(noteWrites,"create_new")}};
  for (const p of paths) {
    const match = /^<%\*\n([\s\S]*?)\n-%>\s*$/.exec(read(p));
    assert.ok(match, p);
    await runInNewContext(`(async () => {\n${match[1]}\n})()`, {tp, Notice, Set, ArrayBuffer, TextEncoder, TextDecoder,
      fetch:deny(network,"fetch"), window:{open:deny(network,"open")}, console:{info(){}, error:(...args) => errors.push(args.join(" "))}},
      {filename:p});
  }
  assert.deepEqual(errors, []);
  assert.deepEqual(noteWrites, []); assert.deepEqual(network, []);
  assert.deepEqual(lookedUp, isMobile ? scripts : []);
  return {scripts,noteWrites,network,notices,toggles};
}

for (const device of ["desktop","mobile"]) {
  test(`all three transferred: ${device} Startup actually syncs only local CSS/Appearance`, async t => {
    const {config_folder:configDir, templates} = startup[device];
    const adapter = new Adapter(configDir), mobile = device === "mobile";
    const dir = `${configDir}/snippets`, appearance = `${configDir}/appearance.json`;
    const targets = style.STYLE_FILES.map(s => `${dir}/${s.targetName}`);
    const before = JSON.parse(dec.decode(adapter.files.get(appearance)));
    // Missing snippets on the phone; a stale managed base and unrelated file on desktop.
    if (!mobile) {
      adapter.dirs.add(dir); adapter.files.set(targets[0], enc(style.GENERATED_HEADER+"\n.stale {}"));
      adapter.files.set(`${dir}/private-snippet.css`, enc("/* keep local */"));
    }
    const first = await startupRun(templates,configDir,mobile,adapter);
    assert.deepEqual(first.scripts, [styleScript]);
    assert.deepEqual(mutations(adapter), [...(mobile ? [["mkdir",dir]] : []), ...[...targets,appearance].map(p=>["write",p])]);
    for (const [i,s] of style.STYLE_FILES.entries()) {
      assert.deepEqual(Buffer.from(adapter.files.get(targets[i])), fs.readFileSync(path.join(root,s.sourcePath)));
    }
    if (!mobile) assert.equal(dec.decode(adapter.files.get(`${dir}/private-snippet.css`)), "/* keep local */");
    assert.deepEqual(JSON.parse(dec.decode(adapter.files.get(appearance))),
      {...before, enabledCssSnippets:["private-snippet","obsidian-core","obsidian-core-mobile"]});
    assert.deepEqual([...adapter.enabled], ["private-snippet","obsidian-core","obsidian-core-mobile"]);
    assert.deepEqual(first.toggles, [...style.LEGACY_SNIPPETS.map(n => [n,false]), ...style.CANONICAL_SNIPPETS.map(n => [n,true])]);
    const writes = mutations(adapter).filter(([op]) => op === "write").map(([,p]) => p);
    adapter.log.length = 0;
    const second = await startupRun(templates,configDir,mobile,adapter);
    assert.deepEqual(second.scripts, [styleScript]); assert.deepEqual(mutations(adapter), []); assert.deepEqual(second.toggles, []);
    t.diagnostic("core_startup_effects "+JSON.stringify({device, scripts:first.scripts, config_writes:writes,
      note_ops:first.noteWrites.length, network:first.network.length, second_mutations:mutations(adapter).length}));
  });
}

test("both old registrations in the all profile: Periodic inert, legacy Recurring CSS only", async t => {
  const config = startup.desktop.config_folder, adapter = new Adapter(config);
  const prefix = "98-System/03-template/99-startup/";
  const periodic = await startupRun([prefix+"create_periodic_note.md"],config,false,adapter);
  assert.deepEqual(periodic.scripts, []); assert.deepEqual(mutations(adapter), []);
  const recurring = await startupRun([prefix+"generate-recurring-tasks.md"],config,false,adapter);
  assert.deepEqual(recurring.scripts, [styleScript]);
  const writes = mutations(adapter).filter(([op])=>op==="write").map(([,p])=>p);
  assert.deepEqual(writes, [...style.STYLE_FILES.map(s => `${config}/snippets/${s.targetName}`), `${config}/appearance.json`]);
  t.diagnostic("core_legacy_startup "+JSON.stringify({periodic_calls:periodic.scripts, recurring_calls:recurring.scripts,
    note_ops:periodic.noteWrites.length+recurring.noteWrites.length, network:periodic.network.length+recurring.network.length}));
});
