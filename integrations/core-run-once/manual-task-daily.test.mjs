import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {runInNewContext} from "node:vm";

// Only the QuickAdd/Obsidian APIs and device clock are fixtures. Resolve the registered
// command and load its scripts/templates from the patched public source, not from Automation.
const read = path => readFileSync(path, "utf8");
const manifest = JSON.parse(read("98-System/99-dev/setup/automation-manifest.json"));
const choices = manifest.quickadd.required_choices.filter(c => c.name === "Task: Create");
assert.deepEqual(choices.map(c => c.script), ["98-System/01-script/create_task.js"]);
const dailyTemplate = "98-System/03-template/01-note/daily-note-template.md";
const taskTemplate = "98-System/03-template/01-note/task-note-template.md";
const day = "2025-08-19", due = "2025-08-20", title = "Review release notes";
const stamp = "20250819-142345-678", daily = `00-DailyNote/2025/08/${day}.md`;
const task = `02-Task/2025/08/${stamp}-${title}.md`;
const link = `- [[${task.slice(0,-3)}|${title}]]`;
const existing = ["---", "type: daily-review", "---", "# Note", "Human edits: この行を残す  ", "",
  "# Project Progress", "- [B4 report](https://example.invalid/report)", "",
  "# Tasks", "- [[02-Task/older|Existing task]]", "", "# Related", "- Existing reference", ""].join("\r\n");
const renderedDaily = read(dailyTemplate).replaceAll("<% moment(tp.file.title, 'YYYY-MM-DD').format('YYYY') %>", "2025")
  .replaceAll("<% moment(tp.file.title, 'YYYY-MM-DD').format('YYYY-MM') %>", "2025-08").replaceAll("<% tp.file.title %>", day);
assert.ok(renderedDaily.includes("[[01-MonthlyNote/2025/2025-08]]") && !renderedDaily.includes("<%"));

function moment(value, format, strict) {
  if (value !== undefined) {
    assert.deepEqual([value, format, strict], [due, "YYYY-MM-DD", true]);
    return {isValid:() => true, format:f => { assert.equal(f, "YYYY-MM-DD"); return due; }};
  }
  const clock = {YYYY:"2025", MM:"08", "YYYY-MM":"2025-08", "YYYY-MM-DD":day, "YYYYMMDD-HHmmss-SSS":stamp};
  return {format:f => { assert.ok(Object.hasOwn(clock,f), f); return clock[f]; }};
}

async function exercise(hasDaily) {
  const nodes = new Map(), writes = [], reads = [], notices = [];
  const parent = p => p.slice(0, Math.max(0, p.lastIndexOf("/")));
  function seedFolder(p) {
    if (p && !nodes.has(p)) { seedFolder(parent(p)); nodes.set(p, {path:p}); }
  }
  function add(p, content) {
    assert.ok(!nodes.has(p) && nodes.has(parent(p)));
    const file = {path:p, basename:p.split("/").at(-1).replace(/\.[^.]+$/, ""), extension:p.split(".").at(-1), content};
    nodes.set(p, file);
    return file;
  }
  for (const p of [dailyTemplate, taskTemplate, ...["task_creation_utils", "task_dependency_creation_utils",
    "reference_utils", "entity_reference_utils", "entity_meta_utils", "reference_runtime_utils", "task_meta_utils"
  ].map(n => `98-System/01-script/${n}.js`)]) { seedFolder(parent(p)); add(p, read(p)); }
  if (hasDaily) { seedFolder(parent(daily)); add(daily, existing); }
  const app = {
    vault: {
      getAbstractFileByPath:p => nodes.get(p) ?? null,
      getMarkdownFiles:() => [...nodes.values()].filter(f => f.extension === "md"),
      async read(f) { assert.equal(nodes.get(f.path), f); reads.push(f.path); return f.content; },
      async createFolder(p) {
        assert.ok(!nodes.has(p) && (!parent(p) || nodes.has(parent(p))));
        nodes.set(p, {path:p}); writes.push({op:"mkdir",p});
      },
      async create(p, body) { const f = add(p, body); writes.push({op:"create",p,body}); return f; },
      async modify(f, body) { assert.equal(nodes.get(f.path), f); f.content = body; writes.push({op:"modify",p:f.path,body}); },
    },
    workspace:{getActiveFile:() => null}, metadataCache:{getFileCache:() => null},
    fileManager:{generateMarkdownLink:(f,_from,_subpath,label) => `[[${f.path.slice(0,-3)}|${label}]]`},
  };
  const quickAddApi = {
    async inputPrompt(label) {
      assert.ok(["Taskタイトル", "期限を入力"].includes(label));
      return label === "Taskタイトル" ? title : due;
    },
    async suggester(_, options) {
      if (options.includes("high")) return "high";
      if (options.includes("設定しない")) return "設定しない";
      if (options.includes("自由入力")) return "自由入力";
      assert.equal(options[0].kind, "none"); return options[0];
    },
  };
  const mod = {exports:{}}, variables = {};
  runInNewContext(read(choices[0].script), {module:mod, window:{moment},
    Notice:class {constructor(text) { notices.push(text); }}}, {filename:choices[0].script});
  assert.equal(await mod.exports({app, quickAddApi, variables}), task);
  assert.equal(variables.createdTaskPath, task);
  assert.deepEqual(notices, [`Taskを作成しました: ${title}`]);
  return {nodes, writes, reads};
}

for (const hasDaily of [true,false]) {
  test(`registered Task: Create links exactly once (${hasDaily ? "existing" : "missing"} Daily)`, async t => {
    const {nodes, writes, reads} = await exercise(hasDaily);
    const base = hasDaily ? existing : renderedDaily, heading = hasDaily ? "# Tasks\r\n" : "# Tasks\n";
    const body = nodes.get(daily).content;
    assert.deepEqual(Buffer.from(body), Buffer.from(base.replace(heading, heading+link+"\n")));
    const links = body.split(/\r?\n/).filter(line => line === link).length;
    assert.equal(links, 1);
    assert.ok(base.includes("# Project Progress") && reads.includes(taskTemplate));
    assert.equal(reads.includes(dailyTemplate), !hasDaily);
    const content = nodes.get(task).content;
    assert.ok(content.startsWith(`---\ntype: task\ntitle: "${title}"\nsource: "[[${daily.slice(0,-3)}|${day}]]"\ncreated: ${day}\n`));
    assert.ok(content.includes(`\ndue: ${due}\n`) && content.includes("\ntriaged: true\nbacklog: false\n") &&
              content.endsWith(read(taskTemplate).split("---\n").at(-1).replaceAll("__TITLE__",title)));
    const notes = writes.filter(e => e.op !== "mkdir");
    assert.deepEqual(notes.map(e => [e.op,e.p]), [...(hasDaily ? [] : [["create",daily]]), ["create",task], ["modify",daily]]);
    if (!hasDaily) assert.equal(notes[0].body, renderedDaily);
    const monthly = writes.filter(e => e.p.startsWith("01-MonthlyNote/")).length;
    assert.equal(monthly, 0); assert.ok(![...nodes.keys()].some(p => p.startsWith("01-MonthlyNote/")));
    t.diagnostic("core_manual_task "+JSON.stringify({daily:hasDaily ? "existing":"missing",
      task_creates:notes.filter(e => e.p===task && e.op==="create").length,
      daily_creates:notes.filter(e => e.p===daily && e.op==="create").length,
      daily_modifies:notes.filter(e => e.p===daily && e.op==="modify").length,
      links, monthly_writes:monthly, other_daily_bytes_unchanged:body.replace(link+"\n","")===base}));
  });
}
