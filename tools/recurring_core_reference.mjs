// Development-only: allowlisted public Core files. Check bytes before use.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

export const revision = "b447e0cdedaf44333a2655eff312f4785edd1efa";
export const scriptDir = "98-System/01-script";
export const templatePath = "98-System/03-template/01-note/task-note-template.md";
const pins = new Map([
  [`${scriptDir}/task_schedule_utils.js`, "4401cc923152d68b1263998c6de960cf038d5c48875eb9d4de2de5f1dbc52f88"],
  [`${scriptDir}/recurring_task_utils.js`, "9f0960eba1fae88733309a56a71b8822b9bbe75ac008552f254fa289f25bfefc"],
  [`${scriptDir}/task_creation_utils.js`, "4892df2364c3bf82448e414c59ba98c6245901505edb6e6f87a330ca270bd974"],
  [`${scriptDir}/generate_recurring_tasks.js`, "943530c0a4319e9d780ee573cce642d4a0e02779f95cddc5779eb83197528536"],
  [templatePath, "6fcdb0cf6b2bce3041dc559bb133f38c44224957b30a43aadaca8f81a65927fc"],
]);

export async function readCore(paths, args = process.argv.slice(2)) {
  const online = args.length === 1 && args[0] === "--fetch";
  if (!online && !(args.length === 2 && args[0] === "--core-dir")) {
    throw Error("select --fetch or --core-dir <public-Core-checkout>");
  }
  return Promise.all(paths.map(async path => {
    assert.ok(pins.has(path));
    let bytes;
    if (online) {
      const res = await fetch(`https://raw.githubusercontent.com/upiscium/ObsidianCore/${revision}/${path}`,
        {redirect: "error", signal: AbortSignal.timeout(15000)});
      if (!res.ok) throw Error(`cannot fetch pinned ${path}: HTTP ${res.status}`);
      bytes = Buffer.from(await res.arrayBuffer());
    } else {
      bytes = await readFile(join(args[1], path));
    }
    assert.equal(createHash("sha256").update(bytes).digest("hex"), pins.get(path), `Core pin mismatch: ${path}`);
    return bytes.toString("utf8");
  }));
}
