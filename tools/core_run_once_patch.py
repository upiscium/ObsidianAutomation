#!/usr/bin/env python3
"""Print a selected Startup/manual handoff diff from pinned public Core blobs; never apply it."""
import argparse
import difflib
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REV = "b447e0cdedaf44333a2655eff312f4785edd1efa"
BASE = "98-System/01-script/"
DESKTOP = "98-System/03-template/99-startup/startup-desktop.md"
MOBILE = "98-System/03-template/99-startup/startup-mobile.md"
LEGACY = "98-System/03-template/99-startup/generate-recurring-tasks.md"
LEGACY_PERIODIC = "98-System/03-template/99-startup/create_periodic_note.md"
MANIFEST = "98-System/99-dev/setup/automation-manifest.json"
SETUP_DOC = "98-System/99-dev/setup/README.md"
TEST_DIR = "98-System/99-dev/test/"
ORACLES = ".github/test-fixtures/automation-596/"  # NOT on the Core→Vault promotion allowlist
MANUAL_ROUTES = {"recurring": "/core/recurring", "subscription": "/core/subscriptions"}
STARTUP_SCRIPTS = {"periodic": BASE+"create_periodic_note.js", "recurring": BASE+"generate_recurring_tasks.js",
                   "subscription": BASE+"sync_subscriptions.js"}
# "both" is the existing two-manual-entry profile; extending it would silently retire Periodic.
PROFILES = {**{f: (f,) for f in STARTUP_SCRIPTS}, "both": tuple(MANUAL_ROUTES), "all": tuple(STARTUP_SCRIPTS)}
EXPECTED = {
    BASE + "create_periodic_note.js": "cbd48ca7aee90e1363dd0da6a2212330d45d08b0",
    BASE + "generate_recurring_tasks.js": "37266dba049f37316aeb90c2bd2e5e76c9ab89d5",
    BASE + "sync_subscriptions.js": "a0dc7137f75f2e3bd30dda35d33aa799ab66bcbe",
    MOBILE: "9e3fb10740b366cf036506e88f7b0d759835fa0e",
    DESKTOP: "39aa96741e9c2aeb92327f3cb7030f7b870207f4",
    LEGACY: "4e5e88390ad5638929f508d9598dd53c311db265",
    LEGACY_PERIODIC: "7d4ab971669f7a16ae397433469c0a3b7084e57a",
    MANIFEST: "53c2aea70d3c121610380248bd2ddc05ee52dee0",
    SETUP_DOC: "e92a7dbb8339e74086ddee45b60e45c56674e5c1",
    TEST_DIR+"recurring-startup-contracts.test.mjs": "1e87291437ab5651c8a954fbd7d63e5cdcc42f0c",
    TEST_DIR+"templater-wrapper-contracts.test.mjs": "f7f6e30b3952277cc7b1ac525fce17925e38e757",
    TEST_DIR+"recurring-task-contracts.test.mjs": "bffa59758a2611eed8d989e9588e267915d0f6ac",
    TEST_DIR+"subscription-runtime.test.mjs": "185aa9bb956fbdde8b885e594a481c1153d39735",
    TEST_DIR+"subscription-auto.test.mjs": "d4110467377ed63f58b159e8e588acebf51475f4",
    TEST_DIR+"finance-organization.test.mjs": "61cc5003e4eecdfc07df08eb5f4af9182d9be9db",
    "98-System/00-command/generate_recurring_tasks.md": "86602c041f23988c43549291a465bdc332ec1c29",
    "98-System/00-command/sync_subscriptions.md": "5b2b5baafa448818c966d64d6caaa7dece25d36b",
}
MOBILE_PERIODIC = '''  try {
    await runCoreScript("periodic");
  } catch (error) {
    console.error("Mobile Periodic startup failed:", error);
    new MobileNotice("Periodic Note起動時生成に失敗しました。");
  }
'''
MOBILE_RECURRING = '''  try {
    await runCoreScript("recurring");
  } catch (error) {
    console.error("Mobile Recurring Task startup failed:", error);
    new MobileNotice("Recurring Task起動時生成に失敗しました。設定とログを確認してください。");
  }
'''
MOBILE_SUB = '''  try {
    // Only the mobile profile writes automatic Subscription charges.
    const result = await runCoreScript("subscription", null, {
      automatic: true, silent: true,
    });
    if (!result?.ok) {
      new MobileNotice("サブスク自動計上に失敗しました。Subscription設定・Monthly Note・接続を確認してください。", 8000);
    } else if (result.added > 0) {
      new MobileNotice(`サブスク自動計上: ${result.added}件追加しました。`);
    }
  } catch (error) {
    console.error("Mobile Subscription startup failed:", error);
    new MobileNotice("サブスク自動計上でエラーが発生しました。", 8000);
  }
'''
LEGACY_BLOCK = '''try {
  await tp.user.generate_recurring_tasks(tp);
} catch (error) {
  console.error("Recurring Task startup generation failed:", error);
  new Notice("Recurring Taskの起動時生成に失敗しました。Dashboardの手動生成を実行してください。");
}
'''
# Keep the filenames for existing registrations. An old wrapper calling the new
# module also cannot create a pair. Do not replace this unattended call with Run Once.
PERIODIC_WRAPPER = "<%*\n// Periodic Startup is delegated. Retained for old registrations; intentionally no action.\n-%>\n"
PERIODIC_STUB = '''// Compatibility entry only: this source profile delegates the unattended pair to Automation.
module.exports = async function createPeriodicNote(tp) {
  return { ok: false, reason: "periodic_startup_delegated", createdDaily: false, createdMonthly: false };
};
'''


def render(template, feature):
    marker = "const FEATURE = '__FEATURE__';"
    if feature not in ("recurring", "subscription") or template.count(marker) != 1:
        raise ValueError("launcher template marker mismatch")
    return template.replace(marker, f"const FEATURE = '{feature}';")


def profile(blobs, selected):
    """The selected source profile must not advertise the retired phone writer."""
    manifest = json.loads(blobs[MANIFEST])
    tpl = manifest["templater"]
    notes = {"periodic": "Daily/Monthly Notes", "recurring": "Recurring Tasks", "subscription": "due Subscription posting"}
    steps = ["CSS"] + [label for feature, label in notes.items() if feature not in selected]
    manual = {k: v for k, v in MANUAL_ROUTES.items() if k in selected}
    for entry in tpl["startup_templates"]:
        if entry["profile"] == "desktop":
            entry["purpose"] = "Device-guarded desktop startup: CSS"
        elif entry["profile"] == "mobile":
            entry["purpose"] = "Mobile fixed-path Startup: " + ", ".join(steps)
        elif entry["template"] == LEGACY and "recurring" in selected:
            entry["purpose"] = "Compatibility path: CSS only; unregister duplicate Startup entries"
        elif entry["template"] == LEGACY_PERIODIC and "periodic" in selected:
            entry["purpose"] = "Inert compatibility path: no Daily/Monthly creation; unregister on both profiles"
    cfg = tpl["startup_configuration"]
    for feature in STARTUP_SCRIPTS:
        # Source ownership, not evidence that a service is running or that a device has synced.
        cfg[feature+"_writer_profile"] = "automation" if feature in selected else "mobile"
    if "subscription" in selected:
        cfg["profiles"]["mobile"]["subscription_writer"] = False
        cfg["fallback"] = "Explicit server Run Once only; no implicit local writer"
    tpl["manual_run_once"] = manual
    original = blobs[SETUP_DOC]
    start = original.index("3. On the **PC only**")
    end = original.index("### Core CSS distribution", start)
    # Replace the old deployment instructions (“designate desktop as sole writer” etc.),
    # not the registration/backup steps, unrelated plugin config, or CSS delivery documentation.
    guide = (f"3. PC: register only `{DESKTOP}` (CSS).\n"
             f"4. Phone: register only `{MOBILE}` ({', '.join(steps)}). Do not register additional legacy wrappers.\n\n"
             "**Source profile, not a deployment receipt.** ")
    if "periodic" in selected:
        guide += ("Unattended Daily/Monthly Notes belong to Automation. Startup no longer invokes a Periodic "
                  "writer. The legacy Periodic template and callable neither create the pair nor submit a "
                  "request; this source profile does not enable any Job. ")
    else:
        guide += "Mobile still creates missing Daily/Monthly Notes at Startup. "
    if manual:
        guide += ("Manual " + " / ".join(manual) + " now opens the enrolled Automation Dashboard. "
                  "Opening is not execution. Confirm Run Once there; if the response is lost, reopen in the same "
                  "browser and look up the retained request ID. There is no local write fallback for those commands. ")
    guide += ("Unselected writers stay local. QuickAdd `Task: Create` still ensures a missing Daily and adds its "
              "link under `# Tasks`; the B4 `# Project Progress` section and normal note opening are separate. "
              "CSS/Appearance stays per device. Inventory every participating device, including offline ones, "
              "before enabling a server writer. For rollback stop admissions and reconcile in-flight work first.\n\n")
    return {MANIFEST: (blobs[MANIFEST], json.dumps(manifest, ensure_ascii=False, indent=2)+"\n"),
            SETUP_DOC: (original, original[:start]+guide+original[end:])}


def client_contracts(blobs, manual, assets):
    """Keep historical byte/FX/idempotence oracles offline; test the actual migrated entry separately."""
    changes = {}
    paths = {"recurring": "generate_recurring_tasks", "subscription": "sync_subscriptions"}
    for feature in manual:
        name = paths[feature]
        public = BASE+name+".js"
        oracle = ORACLES+name+".txt"
        changes[oracle] = ("", blobs[public])  # read as text by existing synthetic Node tests only
        files = (("recurring-task-contracts", "readCommonJsFunction", 1),) if feature == "recurring" else (
            ("subscription-runtime", "commonJs", 3), ("subscription-auto", "commonJs", 1))
        for test, loader, count in files:
            path = TEST_DIR+test+".test.mjs"
            text = blobs[path]
            call = f'{loader}("{public}")'
            if text.count(call) != count:
                raise ValueError("unexpected legacy oracle callers")
            changes[path] = (text, "// Pre-migration writer parity is an offline test oracle, not a client fallback.\n" +
                             text.replace(call, f'{loader}("{oracle}")'))
    if "subscription" in manual:
        for test, variable in (("subscription-runtime", "sync"), ("finance-organization", "syncScript")):
            path = TEST_DIR+test+".test.mjs"
            text = changes.get(path, (None,blobs[path]))[1]
            text = text.replace(f"assert.match({variable}, /subscription_runtime_utils\\.js/);",
                                f"assert.doesNotMatch({variable}, /subscription_runtime_utils\\.js/);")
            text = text.replace("assert.match(sync, /U\\.CONFIG\\.registryFolder/);",
                                'assert.match(sync, /const FEATURE = \'subscription\'/);')
            text = text.replace("assert.match(canonical, /subscription_runtime_utils\\.js/);",
                                "assert.doesNotMatch(canonical, /subscription_runtime_utils\\.js/);")
            changes[path] = (blobs[path], text)
    changes[TEST_DIR+"manual-core-handoff.test.mjs"] = ("", (assets/"manual-core-handoff.test.mjs").read_text())
    return changes


def main():
    from core_profile_startup_tests import update_startup_tests
    parser = argparse.ArgumentParser()
    parser.add_argument("--core-dir", required=True, type=Path)
    parser.add_argument("--feature", choices=PROFILES, required=True,
                        help="both: Recurring + Subscription; all: also transfer unattended Daily/Monthly")
    args = parser.parse_args()
    selected = PROFILES[args.feature]
    try:
        head = subprocess.run(["git", "-C", str(args.core_dir), "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        if head != REV:
            raise ValueError("input HEAD is not the pinned revision")
        blobs = {}
        for path, expected in EXPECTED.items():
            raw = subprocess.run(["git", "-C", str(args.core_dir), "cat-file", "blob", f"{REV}:{path}"],
                                 check=True, capture_output=True).stdout
            if hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() != expected:
                raise ValueError(f"unexpected blob: {path}")
            blobs[path] = raw.decode("utf-8")
        assets = Path(__file__).resolve().parents[1]/"integrations/core-run-once"
        changes = profile(blobs, selected)
        changes.update(update_startup_tests(blobs, TEST_DIR, periodic_transferred="periodic" in selected))
        manual = tuple(f for f in selected if f in MANUAL_ROUTES)
        if manual:
            changes.update(client_contracts(blobs, manual, assets))
            template = (assets/"launcher.js").read_text(encoding="utf-8")
            # Manual wrappers are deliberately verified as pinned blobs, not modified.
            for feature in manual:
                path = STARTUP_SCRIPTS[feature]
                changes[path] = (blobs[path], render(template, feature))
        if "periodic" in selected:
            path = STARTUP_SCRIPTS["periodic"]
            changes[path] = (blobs[path], PERIODIC_STUB)
            changes[LEGACY_PERIODIC] = (blobs[LEGACY_PERIODIC], PERIODIC_WRAPPER)
            test = "manual-task-daily.test.mjs"
            changes[TEST_DIR+test] = ("", (assets/test).read_text(encoding="utf-8"))
        if args.feature == "all":
            test = "startup-css-only.test.mjs"
            changes[TEST_DIR+test] = ("", (assets/test).read_text(encoding="utf-8"))
        mobile = blobs[MOBILE]
        for feature, snippet in (("periodic", MOBILE_PERIODIC), ("recurring", MOBILE_RECURRING), ("subscription", MOBILE_SUB)):
            if feature in selected:
                if mobile.count(snippet) != 1:
                    raise ValueError(f"startup block mismatch: {feature}")
                mobile = mobile.replace(snippet, "")
                binding = f'    {feature}: "{STARTUP_SCRIPTS[feature]}",\n'
                if mobile.count(binding) != 1:
                    raise ValueError(f"startup source mismatch: {feature}")
                mobile = mobile.replace(binding, "")
        if mobile != blobs[MOBILE]:
            mobile = mobile.replace("only the four trusted Core modules", "only the listed trusted Core modules")
            changes[MOBILE] = (blobs[MOBILE], mobile)
        if "recurring" in selected:
            legacy = blobs[LEGACY]
            if legacy.count(LEGACY_BLOCK) != 1:
                raise ValueError("legacy startup block mismatch")
            updated = legacy.replace(LEGACY_BLOCK, "")
            changes[LEGACY] = (legacy, updated)
        output = []
        for path, (old, new) in changes.items():
            output.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                               fromfile=f"a/{path}" if old else "/dev/null", tofile=f"b/{path}"))
        sys.stdout.writelines(output)
    except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError) as exc:
        print(f"core_run_once_patch: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
