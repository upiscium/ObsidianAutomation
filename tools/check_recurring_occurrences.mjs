// Development-only differential check. No Vault, plugin, npm install or writer.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { createContext, runInContext } from "node:vm";
import { readCore, revision, scriptDir } from "./recurring_core_reference.mjs";

// Check both blobs *before* interpreting either expression. No Obsidian
// globals or Node APIs are needed by these two exact, reviewed utilities.
const sources = await readCore([`${scriptDir}/task_schedule_utils.js`, `${scriptDir}/recurring_task_utils.js`]);
const context = createContext({}, {codeGeneration: {strings: false, wasm: false}});
const schedule = runInContext(sources[0], context);
const recurring = runInContext(sources[1], context)(schedule);
const golden = JSON.parse(await readFile(new URL("../tests/fixtures/recurring_occurrences.json", import.meta.url)));
const cases = [...golden];

// Exercise both sides of anchors, month lengths, leap day and a year boundary.
// This generates *inputs*, not expected dates; the Core generator's functions
// produce every reference array below (not the UI-only nextOccurrences).
for (const anchor of ["2023-12-28", "2024-01-31", "2024-02-29", "2026-08-05"]) {
  for (const delta of [-7, 0, 11, 34]) {
    const today = new Date(Date.parse(`${anchor}T00:00:00Z`) + delta * 86400000).toISOString().slice(0, 10);
    for (const interval of [1, 2, 3]) for (const lookahead_days of [0, 7, 90]) {
      for (const rule of [
        {frequency: "daily"}, {frequency: "weekly"}, {frequency: "weekly", weekdays: [7, 1, 4]},
        {frequency: "monthly"}, {frequency: "monthly", month_week: 2, month_weekday: 2},
        {frequency: "monthly", month_week: 5, month_weekday: 1},
        {frequency: "monthly", month_week: "last", month_weekday: 1},
      ]) {
        cases.push({today, definition: {type: "recurring-task", uid: "rct_grid", title: "Grid",
          enabled: true, anchor, interval, lookahead_days, ...rule}});
      }
    }
  }
}
const python = spawnSync("python3", ["-E", "-B", "-S", "-c", `
import json, sys
from datetime import date
from obsidian_automation.recurring_occurrences import plan_recurring_occurrences
json.dump([[d.isoformat() for d in plan_recurring_occurrences(c["definition"], today=date.fromisoformat(c["today"]))]
           for c in json.load(sys.stdin)], sys.stdout)
`], {cwd: fileURLToPath(new URL("../src/", import.meta.url)), encoding: "utf8", timeout: 30000,
  input: JSON.stringify(cases), maxBuffer: 4 * 1024 * 1024});
if (python.error) throw python.error;
assert.equal(python.status, 0, python.stderr);
const actual = JSON.parse(python.stdout);
assert.equal(actual.length, cases.length);
for (const [i, c] of cases.entries()) {
  const label = c.name ?? JSON.stringify([c.today, c.definition]);
  const core = Array.from(recurring.occurrencesInWindow(recurring.normalizeDefinition(c.definition), c.today));
  if (i < golden.length) assert.deepEqual(c.expected, core, `golden vs Core: ${label}`);
  assert.deepEqual(actual[i], core, `Python vs Core: ${label}`);
}
console.log(`Core ${revision}: both SHA-256 pins verified`);
console.log(`PASS: ${golden.length} golden + ${cases.length - golden.length} grid cases; identical occurrence dates`);
