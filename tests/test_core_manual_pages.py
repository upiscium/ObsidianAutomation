"""Only the existing manual flag enables its Core confirmation page; navigation is inert."""
from obsidian_automation import admin_dashboard
from test_periodic_preview_http import serving
from test_recurring_run_once_http import _request


def test_only_the_selected_manual_service_supplies_a_fixed_confirmation_page():
    class Manual:
        manual_enabled = True
        def __getattr__(self, _):
            raise AssertionError("a page GET/HEAD must not read a receipt or submit")
    for service, page, other in (("recurring","/core/recurring","/core/subscriptions"),
                                  ("subscription","/core/subscriptions","/core/recurring")):
        with admin_dashboard.make_server(port=0, **{service+"_run_once":Manual()}) as app, serving(app) as port:
            code, body = _request(port, "GET", page)
            assert code == 200 and b"/static/core-request-slot.js" in body
            assert b"/api/" not in body and body.count(b"-run-once.js") == 2
            assert _request(port, "HEAD", page) == (200,b"")
            assert _request(port, "GET", "/static/core-request-slot.js")[0] == 200
            assert _request(port, "GET", page, headers={"Host":"untrusted.invalid"})[0] == 403
            for bad in (other, page+"/", page+"?run=1", "/"+page, "/core/periodic"):
                assert _request(port, "GET", bad)[0] == 404
            assert _request(port, "POST", page)[0] == 405
    # A saved schedule, or the Periodic manual flag, cannot mount the new client.
    with admin_dashboard.make_server(port=0, periodic_run_once=Manual(), recurring_settings=object(),
                                     subscription_settings=object()) as app, serving(app) as port:
        for p in ("/core/recurring","/core/subscriptions","/static/core-request-slot.js"):
            assert _request(port, "GET", p)[0] == 404
