// Developer-only differential oracle. Core sees only in-memory files and a fake quote.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { createContext, runInContext } from "node:vm";
import { spawnSync } from "node:child_process";

const revision = "b447e0cdedaf44333a2655eff312f4785edd1efa";
const scriptPath = "98-System/01-script/sync_subscriptions.js";
const runtimePath = "98-System/05-lib/finance/subscription_runtime_utils.js";
const fxPath = "98-System/05-lib/finance/subscription_fx_utils.js";
const pins = new Map([[scriptPath, ["a0dc7137f75f2e3bd30dda35d33aa799ab66bcbe", 10754]],
  [runtimePath, ["adbe04486ebc154c0ecddb496b84552e0fbbad33", 12189]],
  [fxPath, ["5ca35276319e2822e1fbf96c53e01182014542be", 2146]]]);
const paths = [...pins.keys()].sort();
const args = process.argv.slice(2);
const fetchMode = args.length === 1 && args[0] === "--fetch";
if (!fetchMode && !(args.length === 2 && args[0] === "--core-dir"))
  throw Error("select --fetch or --core-dir <public-ObsidianCore-checkout>");

const source = new Map();
for (const path of paths) {
  let bytes;
  if (fetchMode) {
    const response = await fetch(`https://raw.githubusercontent.com/upiscium/ObsidianCore/${revision}/${path}`,
      { redirect: "error", signal: AbortSignal.timeout(15000) });
    if (!response.ok) throw Error(`cannot fetch pinned ${path}: HTTP ${response.status}`);
    bytes = Buffer.from(await response.arrayBuffer());
  } else bytes = await readFile(join(args[1], path));
  const [sha, size] = pins.get(path);
  assert.equal(bytes.length, size, `Core size mismatch: ${path}`);
  assert.equal(createHash("sha1").update(Buffer.concat([Buffer.from(`blob ${bytes.length}\0`), bytes])).digest("hex"),
    sha, `Core git blob mismatch: ${path}`);
  source.set(path, bytes.toString("utf8"));
}

const fixtureUrl = new URL("../tests/fixtures/subscription_core_batches.json", import.meta.url);
const batches = JSON.parse(await readFile(fixtureUrl, "utf8")).batches;

async function runCore(batch) {
  const files = new Map(paths.map(p => [p, { path: p, extension: "js" }]));
  const contents = new Map(source);
  const month = batch.automatic ? batch.today.slice(0, 7) : batch.target_month;
  const monthlyPath = `01-MonthlyNote/${month.slice(0, 4)}/${month}.md`;
  const monthly = { path: monthlyPath, extension: "md", basename: month };
  files.set(monthlyPath, monthly);
  contents.set(monthlyPath, batch.monthly_content);
  for (const path of Object.keys(batch.definitions).sort()) files.set(path,
    { path, extension: "md", basename: path.split("/").at(-1).replace(/\.md$/, "") });
  let current = batch.monthly_content, processCalls = 0, fxCalls = 0;
  const vault = {
    getMarkdownFiles: () => Object.keys(batch.definitions).sort().map(p => files.get(p)),
    getAbstractFileByPath: p => files.get(p) ?? null,
    getFileByPath: p => files.get(p) ?? null,
    read: async f => { assert.ok(contents.has(f.path)); return contents.get(f.path); },
    process: async (f, callback) => {
      assert.equal(f.path, monthlyPath);
      processCalls++;
      current = callback(current);
      contents.set(monthlyPath, current);
      return current;
    }
  };
  const app = { vault, workspace: { getActiveFile: () => monthly },
    metadataCache: { getFileCache: f => ({ frontmatter: batch.definitions[f.path] }) } };
  const tp = { app };
  const context = createContext({ module: { exports: {} }, console: { error() {} } },
    { codeGeneration: { strings: false, wasm: false } });
  const helpers = new Map([runtimePath, fxPath].map(p => {
    const src = source.get(p);
    return [`"use strict"; return (${src});`, runInContext(src, context)];
  }));
  // The two reviewed Core loaders call new Function. No other expression,
  // including anything from a note, is admitted.
  context.Function = function (literal) {
    assert.ok(helpers.has(literal));
    return () => helpers.get(literal);
  };
  runInContext(source.get(scriptPath), context);
  const exported = context.module.exports;
  assert.equal(typeof exported, "function", "unexpected Core export shape");
  const result = await exported(tp, batch.target_month, {
    automatic: batch.automatic, today: batch.today, silent: true,
    requestUrl: async ({url, method}) => {
      assert.equal(url, "https://api.frankfurter.dev/v2/rate/usd/jpy");
      assert.equal(method, "GET");
      fxCalls++;
      return { status: 200, json: batch.quote };
    }
  });
  return { result, content: current, processCalls, fxCalls };
}

const python = spawnSync("python3", ["-E", "-B", "-S", "-c", `
import base64, json, sys
from datetime import date
from obsidian_automation.subscription_plans import plan_subscription_postings, SubscriptionPlanError
out = []
for b in json.load(sys.stdin):
    try:
        r = plan_subscription_postings(b["definitions"], today=date.fromisoformat(b["today"]),
            monthly_content=b["monthly_content"].encode(), target_month=b["target_month"],
            automatic=b["automatic"], quote=b["quote"])
        out.append({"ok": True, "path": r.path, "keys": list(r.keys),
                    "content": base64.b64encode(r.content).decode()})
    except SubscriptionPlanError as e:
        out.append({"ok": False, "error": str(e)})
print(json.dumps(out))
`], { cwd: fileURLToPath(new URL("../src/", import.meta.url)), encoding: "utf8", timeout: 30000,
  input: JSON.stringify(batches), maxBuffer: 4 * 1024 * 1024 });
if (python.error) throw python.error;
assert.equal(python.status, 0, python.stderr);
const plans = JSON.parse(python.stdout);
assert.equal(plans.length, batches.length);
let postings = 0;
let refusals = 0;
const inlineKeys = text => [...text.matchAll(/\[subscription_key::\s*([^\]]+?)\s*\]/g)].map(m => m[1].trim());
for (const [i, batch] of batches.entries()) {
  const core = await runCore(batch), plan = plans[i];
  assert.equal(plan.ok, !batch.expect.error, `${batch.name}: unexpected Python result: ${plan.error}`);
  assert.equal(core.fxCalls, batch.expect.fxCalls, `${batch.name}: FX request count`);
  if (plan.ok) {
    assert.equal(core.result.ok, true, `${batch.name}: Core refused valid plan`);
    assert.ok(Buffer.from(core.content).equals(Buffer.from(plan.content, "base64")), `${batch.name}: Monthly bytes differ`);
    const old = new Set(inlineKeys(batch.monthly_content));
    assert.deepEqual(inlineKeys(core.content).filter(k => !old.has(k)), plan.keys, `${batch.name}: added keys differ`);
    assert.deepEqual(plan.keys, batch.expect.keys);
    if (core.result.reason === "empty_registry") assert.equal(core.result.targetPath, undefined);
    else assert.equal(core.result.targetPath, plan.path);
    assert.equal(core.result.added, plan.keys.length);
    assert.equal(core.processCalls, Number(plan.keys.length > 0));
    if (batch.expect.reason) assert.equal(core.result.reason, batch.expect.reason);
    postings += plan.keys.length;
  } else {
    refusals++;
    assert.equal(plan.error, batch.expect.error);
    assert.equal(core.result.ok, false, `${batch.name}: Core accepted rejected plan`);
    assert.equal(core.result.added, 0);
    assert.equal(core.processCalls, 0);
    assert.equal(core.content, batch.monthly_content, `${batch.name}: refusal mutated Monthly bytes`);
  }
}
console.log(`Core ${revision}: verified script and both finance helpers by git blob SHA-1 and size`);
console.log(`PASS: ${batches.length} batches; ${refusals} joint refusals; ${postings} postings; all accepted Monthly bytes and keys identical`);
