"""Pin and test the actual client source patch. The emitter never applies it."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

MODULE = Path(__file__).resolve().parents[1] / "tools/core_run_once_patch.py"
SPEC = importlib.util.spec_from_file_location("core_run_once_patch", MODULE)
PATCH = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PATCH)

# Public selection contract; independent of the emitter's mapping.
MIGRATED = {"periodic":{"periodic"}, "recurring":{"recurring"}, "subscription":{"subscription"},
            "both":{"recurring","subscription"}, "all":{"periodic","recurring","subscription"}}


def test_template_accepts_only_a_single_marker_and_known_feature():
    marker = "const FEATURE = '__FEATURE__';"
    assert PATCH.render(marker, "recurring") == "const FEATURE = 'recurring';"
    for source, name in (("", "subscription"), (marker+marker, "subscription"), (marker, "periodic"), (marker, "other")):
        with pytest.raises(ValueError):
            PATCH.render(source,name)


def test_unrelated_checkout_has_no_patch_output_or_source_change(tmp_path):
    subprocess.run(["git","init","-q", str(tmp_path)],check=True)
    result = subprocess.run([sys.executable,str(MODULE),"--core-dir",str(tmp_path),"--feature","both"],capture_output=True)
    assert result.returncode != 0 and result.stdout == b"" and {p.name for p in tmp_path.iterdir()} == {".git"}


def patched_public_copy(stage, profile):
    source = os.environ.get("OA596_PUBLIC_CORE")
    if not source:
        pytest.skip("set OA596_PUBLIC_CORE to a disposable pinned public checkout")
    diff = subprocess.check_output([sys.executable,str(MODULE),"--core-dir", source,"--feature",profile])
    # No commits, no changes to SOURCE. Exercise even test-oracle additions in a clean disposable checkout.
    subprocess.run(["git","clone","--quiet","--no-local","--no-checkout",source,str(stage)],check=True)
    subprocess.run(["git","checkout","--quiet","--detach",PATCH.REV],cwd=stage,check=True)
    subprocess.run(["git","apply","--check","--whitespace=error-all"],cwd=stage,input=diff,check=True)
    subprocess.run(["git","apply","--index","--whitespace=error-all"],cwd=stage,input=diff,check=True)
    return stage


def _check_profile(stage, profile):
    selected = MIGRATED[profile]
    expected = {PATCH.MANIFEST, PATCH.MOBILE, PATCH.SETUP_DOC, PATCH.TEST_DIR+"recurring-startup-contracts.test.mjs",
                PATCH.TEST_DIR+"templater-wrapper-contracts.test.mjs"}
    manual = {}
    if "periodic" in selected:
        expected.update((PATCH.BASE+"create_periodic_note.js", PATCH.LEGACY_PERIODIC,
                         PATCH.TEST_DIR+"manual-task-daily.test.mjs"))
    if "recurring" in selected:
        manual["recurring"] = "/core/recurring"
        expected.update((PATCH.BASE+"generate_recurring_tasks.js", PATCH.LEGACY, PATCH.ORACLES+"generate_recurring_tasks.txt",
                         PATCH.TEST_DIR+"recurring-task-contracts.test.mjs"))
    if "subscription" in selected:
        manual["subscription"] = "/core/subscriptions"
        expected.update((PATCH.BASE+"sync_subscriptions.js", PATCH.ORACLES+"sync_subscriptions.txt"))
        expected.update(PATCH.TEST_DIR+n+".test.mjs" for n in ("finance-organization","subscription-auto","subscription-runtime"))
    if manual:
        expected.add(PATCH.TEST_DIR+"manual-core-handoff.test.mjs")
    if profile == "all":
        expected.add(PATCH.TEST_DIR+"startup-css-only.test.mjs")
    # In particular no changes to Task: Create, helpers, templates, CSS, daily/monthly openers,
    # button bindings, or .obsidian settings. This compares actual staged Git objects.
    paths = subprocess.check_output(["git","diff","--cached","--no-renames","--name-only"],cwd=stage,text=True).splitlines()
    assert set(paths) == expected
    manifest = json.loads((stage/PATCH.MANIFEST).read_bytes())["templater"]
    assert manifest["manual_run_once"] == manual
    cfg = manifest["startup_configuration"]
    assert cfg["profiles"]["mobile"]["subscription_writer"] == ("subscription" not in selected)
    mobile = (stage/PATCH.MOBILE).read_text()
    for feature in ("periodic", "recurring", "subscription"):
        local = feature not in selected
        assert cfg[feature+"_writer_profile"] == ("mobile" if local else "automation")
        assert (f'runCoreScript("{feature}"' in mobile) == local
        assert (f'    {feature}: "98-System/01-script/' in mobile) == local
    assert 'runCoreScript("style")' in mobile


@pytest.mark.parametrize("profile", ["recurring", "subscription", "both", "periodic", "all"])
def test_patched_public_source_suite(tmp_path, profile):
    stage = patched_public_copy(tmp_path/"public", profile)
    _check_profile(stage, profile)
    for rel, args in (("tools/build-styles.mjs",["--check"]), ("validate-repo.mjs",[]),
                      ("tools/system-reference-audit.mjs",["--check-interfaces"])):
        command = subprocess.run(["node","98-System/99-dev/"+rel,*args],cwd=stage,capture_output=True,text=True,timeout=60)
        assert command.returncode == 0, command.stderr + command.stdout[-4000:]
    suite = subprocess.run(["node","--test",*sorted((stage/PATCH.TEST_DIR).glob("*.test.mjs"))],
                           cwd=stage,capture_output=True,text=True,timeout=90)
    failures = [s[:2200] for s in suite.stdout.split("# Subtest:") if "\nnot ok " in s]
    assert suite.returncode == 0, failures or suite.stderr
    for line in suite.stdout.splitlines():
        if line.startswith(("# core_", "# pass ", "# fail ")):
            print(profile, line)
