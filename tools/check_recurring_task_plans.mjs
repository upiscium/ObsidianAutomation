// Run the pinned generator itself against Maps, never Obsidian or a writable Vault.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { createContext, runInContext } from "node:vm";
import { readCore, revision, scriptDir, templatePath } from "./recurring_core_reference.mjs";

const helpers = ["task_schedule_utils.js", "recurring_task_utils.js", "task_creation_utils.js"]
  .map(name => `${scriptDir}/${name}`);
const assets = [...helpers, `${scriptDir}/generate_recurring_tasks.js`, templatePath];
const bytes = await readCore(assets);
const source = new Map(assets.map((p, i) => [p, bytes[i]]));
const fixture = name => new URL(`../tests/fixtures/${name}`, import.meta.url);
assert.equal(await readFile(fixture("recurring_core_task_template.md"), "utf8"), source.get(templatePath));
const batches = [JSON.parse(await readFile(fixture("recurring_task_batch.json"), "utf8"))];
for (const today of ["2023-12-30", "2024-02-28", "2025-12-31"]) {
  const definitions = {};
  for (const [i, [title, start, due]] of [
    ["  入力 \"引用\" \\ $5 🚀  ", "-2", 1], ["No start", null, null], ["Zero offsets", 0, 0],
    ["$$/$&/$`/$'", -1, -1], ["境界", -365, 365], ["start after occurrence", 1, 3],
  ].entries()) {
    definitions[`02-Task/Recurring/Grüppe ${i}/例.md`] = {
      type: "recurring-task", uid: `rct_${i}`, title, enabled: true,
      anchor: today, frequency: "daily", interval: i + 1, lookahead_days: 7,
      start_offset_days: start, due_offset_days: due, priority: [null, "low", "medium", "high"][i % 4],
      workspace: i % 2 ? null : "[[03-Workspace/A|A]]", project: i % 3 ? "[[10-Project/B|B]]" : "",
    };
  }
  batches.push({today, definitions});
}

async function generate({today, definitions}) {
  const files = new Map(), contents = new Map(source), created = new Map();
  function file(path) {
    return {path, basename: path.split("/").at(-1).replace(/\.md$/, ""), extension: path.split(".").at(-1)};
  }
  for (const p of [...assets, ...Object.keys(definitions)]) files.set(p, file(p));
  const app = {
    vault: {
      getMarkdownFiles: () => Object.keys(definitions).map(p => files.get(p)),
      getAbstractFileByPath: p => files.get(p) ?? null,
      read: async f => { assert.ok(contents.has(f.path)); return contents.get(f.path); },
      createFolder: async p => { files.set(p, {path: p}); },
      create: async (p, content) => {
        assert.ok(!files.has(p), "unexpected overwrite in reference");
        files.set(p, file(p));
        created.set(p, content);
      },
    },
    metadataCache: {getFileCache: f => ({frontmatter: definitions[f.path]})},
    fileManager: {generateMarkdownLink: (f, _to, _subpath, alias) => `[[${f.path.slice(0, -3)}|${alias}]]`},
  };
  const context = createContext({module: {exports: {}}, app, window: {moment: () => ({format: () => today})},
    Notice: class {}, console: {log() {}, table() {}}}, {codeGeneration: {strings: false, wasm: false}});
  // The generator's loadExpression uses new Function. Replace only that
  // loader, with an exact lookup of three already-verified utility expressions.
  const loaded = new Map(helpers.map(p => {
    const src = source.get(p);
    return [`"use strict"; return (${src});`, runInContext(src, context)];
  }));
  context.Function = function (literal) {
    assert.ok(loaded.has(literal), "unexpected JS expression");
    return () => loaded.get(literal);
  };
  runInContext(source.get(`${scriptDir}/generate_recurring_tasks.js`), context);
  const receipt = await context.module.exports();
  assert.equal(receipt.errors.length, 0, "Core rejected a reference case");
  assert.equal(receipt.generated, created.size);
  return created;
}

const python = spawnSync("python3", ["-E", "-B", "-S", "-c", `
import base64, json, sys
from datetime import date
from obsidian_automation.recurring_task_plans import plan_recurring_tasks
data = json.load(sys.stdin)
json.dump([[{"path": t.path, "start": t.start.isoformat() if t.start else None, "due": t.due.isoformat(),
             "bytes": base64.b64encode(t.content).decode("ascii")}
            for t in plan_recurring_tasks(b["definitions"], today=date.fromisoformat(b["today"]),
                                         task_template=data["template"].encode())] for b in data["batches"]], sys.stdout)
`], {cwd: fileURLToPath(new URL("../src/", import.meta.url)), encoding: "utf8", timeout: 30000,
  input: JSON.stringify({batches, template: source.get(templatePath)}), maxBuffer: 4 * 1024 * 1024});
if (python.error) throw python.error;
assert.equal(python.status, 0, python.stderr);
const plans = JSON.parse(python.stdout);
assert.equal(plans.length, batches.length);
let count = 0;
for (const [i, batch] of batches.entries()) {
  const expected = await generate(batch);
  assert.deepEqual(plans[i].map(t => t.path), [...expected.keys()].sort());
  for (const {path, start, due, bytes} of plans[i]) {
    const text = expected.get(path);
    assert.equal(start, /^start: (.*)$/m.exec(text)[1] || null);
    assert.equal(due, /^due: (.*)$/m.exec(text)[1]);
    assert.ok(Buffer.from(bytes, "base64").equals(Buffer.from(text, "utf8")), `content differs: ${path}`);
    count++;
  }
}
console.log(`Core ${revision}: pinned generator, three helpers and template verified`);
console.log(`PASS: ${batches.length} batches, ${count} Task v3 plans: paths, Start/Due and complete UTF-8 bytes identical`);
