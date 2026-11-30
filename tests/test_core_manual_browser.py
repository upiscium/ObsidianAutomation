"""Opt-in: pinned public Core command → real Chromium origin/IndexedDB → isolated DAV."""
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

import pytest

from obsidian_automation import admin_dashboard
from obsidian_automation.recurring_job import RecurringJob
from obsidian_automation.snapshot_job import SnapshotJob
from obsidian_automation.subscription_job import SubscriptionJob
from obsidian_automation.subscription_plans import SubscriptionMonth
from obsidian_automation.vault_root_activation import DashboardJobFence
from test_periodic_note_create import setup, VAULT
from test_periodic_preview_http import serving
from test_recurring_inventory import fixture, year_month
from test_recurring_job_runtime import options as recurring_options, NOW as FEB29
from test_recurring_task_create import DESTINATION
from test_subscription_job_dav import options as subscription_options, NOW as JAN31
from test_subscription_posting import original, vault
from test_core_run_once_patch import PATCH, patched_public_copy

ROOT = Path(__file__).resolve().parents[1]
BUTTONS = {
    "dashboard-task-buttons": "af2134a225e74c4d0cd5ff6b378ad6c83cf0f7fb",
    "task-hub-buttons": "ba77abdadea476c290dcb844ec81e53cb015a873",
    "dashboard-subscription-buttons": "35c9b4f0d43080e6e09fe6cca3122611db77db6d",
}
CORE_SITE = "http://core-harness.invalid/"


@pytest.fixture(scope="module")
def client_source(tmp_path_factory):
    # Re-run the client paths on the actual all-three migration diff; the independent
    # source-profile suite checks the exact changed paths on all five disposable copies.
    staged = patched_public_copy(tmp_path_factory.mktemp("public_core_inputs")/"public", "all")
    for bundle, blob in BUTTONS.items():
        data = (staged/f"98-System/02-embed/01-button/{bundle}.md").read_bytes()
        assert hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == blob
    return staged


def _host_inputs(tree, bundle, button, mobile, origin):
    buttons = (tree / f"98-System/02-embed/01-button/{bundle}.md").read_text()
    block, = [b for b in re.findall(r"```meta-bind-button\n(.*?)```", buttons, re.S)
              if re.search(r'^id: "?' + button + r'"?$', b, re.M)]
    assert "type: runTemplaterFile" in block and button in buttons.split("```")[-1]
    rel = re.search(r'templateFile: "?([A-Za-z0-9_/-]+\.md)"?', block)[1]
    template = (tree / rel).read_text()
    assert template.startswith("<%*") and template.rstrip().endswith("-%>")
    name = Path(rel).stem
    return dict(command=template.strip()[3:-3], script=(tree / (PATCH.BASE+name+".js")).read_text(),
                name=name, buttonId=button, label=re.search(r'label: "([^"]+)"', block)[1],
                mobile=mobile, origin=origin)


@pytest.mark.parametrize("feature,bundle,button,mobile", [
    ("recurring", "dashboard-task-buttons", "generate-recurring-tasks", False),
    ("recurring", "task-hub-buttons", "hub-generate-recurring-tasks", True),
    ("subscription", "dashboard-subscription-buttons", "sync-subscriptions", False),
    ("subscription", "dashboard-subscription-buttons", "sync-subscriptions", True),
])
def test_core_command_to_run_once_after_lost_response(client_source, fixture, vault, feature, bundle,
                                                       button, mobile, monkeypatch):
    from playwright.sync_api import sync_playwright, expect
    chrome = shutil.which(os.environ.get("OA596_CHROMIUM", "chromium"))
    assert chrome, "opt-in browser test requires Chromium and Playwright"
    store, dav = fixture
    assert vault == fixture
    year_month(dav)
    selected = VAULT + "/" + SubscriptionMonth("2025-02").path
    dav.file(selected, original("2025-02"))
    dav.nc.perms[selected] = "RGDNVW"
    api = "/api/v1/" + ("recurring" if feature == "recurring" else "subscriptions")
    trace = []
    reply = admin_dashboard.Handler._reply
    def observe(handler, status, *args, **kwargs):
        if handler.path.startswith("/api/"):
            trace.append((handler.command, handler.path, status, handler.headers.get("Origin")))
        if handler.path == api+"/runs" and status == 202:
            handler.close_connection = True
            return  # after SQLite claim/worker submission; ZERO response bytes sent
        return reply(handler, status, *args, **kwargs)
    monkeypatch.setattr(admin_dashboard.Handler, "_reply", observe)
    with closing(SnapshotJob(store.state, None)) as owner:
        fence = DashboardJobFence(store, snapshot_job=owner)
        task = (RecurringJob(store,owner,fence,manual_enabled=True,clock=lambda:FEB29,**recurring_options(dav))
                if feature == "recurring" else
                SubscriptionJob(store,owner,fence,manual_enabled=True,clock=lambda:JAN31,**subscription_options(dav)))
        with task, admin_dashboard.make_server(port=0, **{feature+"_run_once":task}) as app, serving(app) as port, \
                sync_playwright() as pw:
            origin = f"http://127.0.0.1:{port}"
            # Fresh ephemeral context, normal CSP, CORS and sandbox; no user profile, public requests or added headers.
            browser = pw.chromium.launch(executable_path=chrome, chromium_sandbox=True, args=["--no-proxy-server"])
            ctx = browser.new_context(service_workers="block")
            def network(route):
                url = route.request.url
                if url == CORE_SITE:
                    route.fulfill(content_type="text/html", body='<meta charset="utf-8"><button></button><div id="notice"></div>')
                elif urlsplit(url).netloc == f"127.0.0.1:{port}" and url.startswith(origin+"/"):
                    route.continue_()
                else:
                    route.abort()
            ctx.route("**/*", network)
            core = ctx.new_page()
            core.goto(CORE_SITE)
            data = _host_inputs(client_source, bundle, button, mobile, origin)
            core.evaluate((ROOT/"tests/core_command_host.js").read_text(), data)
            def open_from_core():
                core.locator("#"+button).click()
                link = core.get_by_role("link")
                expect(link).to_have_attribute("rel", "noopener noreferrer")
                with ctx.expect_page() as opened:
                    link.click()
                tab = opened.value
                tab.wait_for_url(origin + ("/core/recurring" if feature == "recurring" else "/core/subscriptions#2025-02"))
                assert tab.evaluate("window.opener === null")
                return tab
            tab = open_from_core()
            run = tab.locator("#"+feature+"-run")
            expect(run).to_be_enabled()
            rid = tab.locator("#"+feature+"-request-id").input_value()
            assert re.fullmatch(r"[0-9a-f]{32}", rid) and not trace and not dav.calls
            if feature == "subscription":
                expect(tab.locator("#subscription-target-month")).to_have_value("2025-02")
            # A competing tab can already be open before dispatch. It must not POST a different ID.
            competitor = open_from_core()
            expect(competitor.locator("#"+feature+"-run")).to_be_enabled()
            assert competitor.locator("#"+feature+"-request-id").input_value() != rid
            run.click()
            expect(tab.locator("#"+feature+"-run-status")).to_contain_text("送信結果不明")
            expect(run).to_be_disabled()
            competitor.locator("#"+feature+"-run").click()
            expect(competitor.locator("#"+feature+"-run")).to_be_disabled()
            expect(competitor.locator("#"+feature+"-request-id")).to_have_value(rid)
            competitor.close()
            tab.close()  # destroy the first tab, including its sessionStorage
            task._worker.join(10)
            assert not task._worker.is_alive()
            assert trace == [("GET","/api/v1/operation-session",200,None), ("POST",api+"/runs",202,origin)]
            path = DESTINATION if feature == "recurring" else selected
            i, headers = next((i,h) for i,(m,p,h) in enumerate(dav.calls) if m == "PUT" and p == path)
            assert headers.get("If") and (headers.get("If-None-Match") == "*" if feature == "recurring" else "If-Match" in headers)
            assert any(m == "GET" and p == path and h.get("If-Match") for m,p,h in dav.calls[i+1:])
            assert [m for m,_,_ in dav.calls if m not in ("GET","PROPFIND")] == ["PUT"]
            if feature == "recurring":
                assert b"type: task" in dav.contents[path]
                del dav.contents[path], dav.nc.nodes[path]
            else:
                assert dav.contents[path].count(b"[subscription_key:: svc@2025-02]") == 1
                dav.file(path, original("2025-02")+b"human correction")  # key removed
            before = list(dav.calls)
            restored = open_from_core()  # new tab; same public Core command/action and durable browser origin
            lookup = restored.locator("#"+feature+"-lookup")
            expect(lookup).to_be_enabled()
            expect(restored.locator("#"+feature+"-run")).to_be_disabled()
            expect(restored.locator("#"+feature+"-request-id")).to_have_value(rid)
            assert len(trace) == 2
            lookup.click()
            expect(restored.locator("#"+feature+"-run-status")).to_contain_text(
                "新規作成を確認: 1" if feature == "recurring" else "確認件数: 1")
            assert trace[2:] == [("GET", api+"/requests/"+rid, 200, None)]
            assert core.locator("body").get_attribute("data-script-reads") == ("3" if mobile else "0")
            assert dav.calls == before
            assert (path not in dav.contents if feature == "recurring" else dav.contents[path] == original("2025-02")+b"human correction")
            print(json.dumps({"button":button, "wrapper":"mobile" if mobile else "desktop",
                              "chromium":browser.version, "first_dav":Counter(m for m,_,_ in before),
                              "dropped":202,"same_id_receipt_http":trace[-1][2],
                              "lookup_extra_dav":len(dav.calls)-len(before),"total_post":sum(m=="POST" for m,*_ in trace)}))
            ctx.close()
            browser.close()
