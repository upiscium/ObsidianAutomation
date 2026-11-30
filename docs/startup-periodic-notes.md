# Startup migration: create-only Daily and Monthly notes (#596)

`ensure_periodic_note` connects the planner to a **disabled-by-default,
internal** WebDAV writer. It takes one `PeriodicTarget`, not a URL, a path,
note bytes or a preview to upload. The Periodic Notes schedule checks both
roles; the opted-in B4 publisher requests one Daily and the independent
Subscription Job requests one Monthly as prerequisites.

## What the planner produces

`periodic_targets(clock)` selects today's Daily and the current Monthly in
`Asia/Tokyo`. B4 can explicitly request one additional target: yesterday's
Daily in JST (including across a month/year boundary). It does not request
last month's Monthly or all missed dates.

`plan_periodic_note` takes a typed target, the target's observed kind, and a
reader scoped to the System template folder. A file means **preserve** without
reading its contents or even fetching a template. Only confirmed `absent`
permits a create plan; a folder, access error or unknown result cannot.
`preview()` reports role-relative paths, the reviewed template revision and
hashes, never the note body. It is not a receipt that a remote write succeeded.

The [Core templates at `b447e0c`](https://github.com/upiscium/ObsidianCore/tree/b447e0cdedaf44333a2655eff312f4785edd1efa/98-System/03-template/01-note)
are the reference. Production code contains only their SHA-256 pins and three
literal title/date substitutions, not a second runtime template or a JS
interpreter. A template edit requires a new review, fixture and pin; do not
learn a new trusted digest from an unverified Vault response. Tests reconstruct
the pinned public Git blobs and compare the rendered **entire note**, including
Japanese headings, plugin blocks and significant whitespace.

## WebUI: explicit Periodic dry-run (default Off)

`obsidian-snapshot-app --state … --periodic-dry-run` adds **Periodic Notes ·
読み取り専用の試算** in Global System Settings. Click **試算する** to see the
proposed action separately for today's Daily and the current Monthly. This is
an explicit observation, **not a saved schedule mode**, and neither schedules a
job nor enables the Run Once writer. There is no automatic lookup on page load.

Only `POST /api/v1/periodic/previews`, with exactly `{}`, matching Host/Origin
and a fresh one-use CSRF token, performs this read. No date, folder, role,
request ID, qualification or plan can be supplied. GET/HEAD never plan; when
the flag is absent there is no button/asset and POST returns 405.

The read-only adapter permits counted PROPFINDs on the pinned ancestry of the
two date directories and the System template folder, and strong-ETag GET only
for the two reviewed templates. It requires all six index `ProviderProof` gates:
under the current production `C=UNKNOWN` it refuses before network I/O. It uses
the existing pure planner, preserves an observed regular file **without reading
its content**, and checks the complete listings, JST date and bound source
again before releasing either proposal. A busy fence, conflict, bad template,
or incomplete/changed inventory returns **no partial pair**.

`preview_ready` describes only what was proposed when the authorized index was
read. A `create_if_absent` proposal includes the reviewed template SHA-256 and
rendered-content SHA-256, **not** note bytes or a reusable write precondition.
A `preserve` observation has neither hash. `can_execute` is always false; the
preview updates neither manual receipts nor `last_confirmed`. Any separate real
run starts its own admission and fresh checks.

The preview checks current-period pending slots without instantiating either
journal writer. It never creates a missing DB/table, arms a create, reconciles
an append, or retires an intent. In the existing private rollback-journal DB it
reads only the existence of matching keys (`mode=ro&immutable=1`); unsafe
ownership, mode, links, sidecars, WAL headers, changed files or unknown schema
block the preview. A current create intent blocks the pair. A current append
intent blocks a proposal to replace a **missing** Monthly; an existing Monthly
can be reported as preserved, without inspecting its keys.

```sh
pytest -q -s tests/test_periodic_preview.py::test_missing_pair_and_existing_hand_edit_are_only_plans
pytest -q tests/test_periodic_preview.py tests/test_periodic_preview_http.py tests/test_preview_pending.py
node --test tests/periodic_preview.test.cjs
```

With both notes and civil date directories missing in the isolated DAV:

```text
{"preview_actions": ["create_if_absent", "create_if_absent"], "dav_methods": {"PROPFIND": 29, "GET": 2}, "mutations": 0, "intent_db_created": false}
```

Both hashes match the independently rendered synthetic Core fixtures. Separate
tests cover changed inputs and unreadable evidence, retained intent DB bytes,
unchanged execution receipts, concurrent clicks, and the actual served JS
through the fresh app over loopback to Unix-socket DAV. This does not attest a
real provider's index or retire a device-side writer.

## What the writer may create

Under the local Job fence, the writer resolves the saved #303 account and
activated root pin, re-walks the DAV identity chain and checks the #584
role mapping. Daily and System follow the configured roles (or verified
defaults when no mapping exists). Monthly uses the existing `01-MonthlyNote`
folder named in the Core template; it does not add a seventh role. Only
missing civil year/month directories below a verified destination may be
created, never the Vault or a role root.

Both `MKCOL` and `PUT` send `If-None-Match: *` on the new member **and** a
tagged WebDAV `If` condition on the observed parent collection's strong ETag.
The first condition protects an existing note; it does not protect against
a parent being replaced between the listing and the write. After obtaining
the parent tag, the writer re-walks the chain and uses the **original** tag
for the mutation. A separate server-internal `QualifiedCreateScope` is
required for **any** remote write.
Only supply it for a provider independently shown to enforce both conditions
at the instant of creation and to reject a changed ancestor binding (or
exclude such changes). A strong ETag on an ordinary WebDAV collection is
not proof of these properties. There is no production issuer; #303's
restricted read verification or `enabled=True` alone does not authorize a write.

## How to interpret a result

| Result | Evidence |
| --- | --- |
| `preserved` | A regular note was observed before arming an intent. No note GET or PUT; if present on first observation the template is not fetched either. |
| `created_verified` | A conditional PUT returned 201, the entire GET body matched the intended SHA-256, and a re-walk confirmed the same parent, file ID and ETag. |
| `reconciled` | Matching bytes and identity were verified after a 412, an ambiguous response, or a previous attempt. This does **not** identify who created the note. |
| `conflict` | The observed contents differ. Leave the note untouched; the intent stays pending. |
| `unconfirmed` / `blocked` | No verified create. Absence, unreadable or changing state, a failed precondition or lack of authority is not a successful write. |

Before the first note PUT, the writer commits a private SQLite intent in
`periodic-create.sqlite3` (one slot per role and date). It records the scope
and intended content digests and a nonce, **not** the note. A later invocation
with that slot only rechecks the same scope and reads the note with `If-Match`.
A crash before the PUT can therefore leave a pending, absent note. Keep the
intent for investigation: no automatic retry, overwrite, compensating DELETE
or timeout-based clearing. Only a matching, stable readback clears that intent.
The scope digest now also binds each ancestor's share classification. Any
local intent left by the earlier ID-only implementation stays unresolved;
it is not silently rebound, resent or discarded. A missing Monthly with an
unresolved **Subscription append** is not recreated by the Periodic Job.

## Periodic Notes schedule (default Off)

`--periodic-notes` on the fresh `obsidian-snapshot-app --state …` app
adds one hook to the **existing** scheduler. Without this flag or the saved
schedule opt-in below there is no
Periodic hook or DAV I/O; `--daily-publish` does not enable it. No extra
service, timer, browser input or production provider qualification is added.

On the first tick after startup, then at the next whole hour in `Asia/Tokyo`
(including midnight), the worker checks just **today's Daily** and **this
month's Monthly**. A late tick checks the current pair once, not each missed
slot. A busy local Job defers admission for up to five minutes or the next
hour, without contacting DAV. A queued run that crosses midnight does not
start a stale create. The clock check is repeated just before sending each
`MKCOL`/`PUT`; an already-sent request still needs its readback.

The `SnapshotJob` owns the process lock and SQLite connection. Periodic
receipts use a separate table, not B2 runs or a second copy of the notes.
Each role has its own result: `confirmed` requires both to be `preserved`,
`created_verified` or `reconciled`. One conflict need not stop the other
role. A restart marks an interrupted attempt as such; it never replays
the old run. An enabled restart within the same hour may check the current
pair again, using the **same** pending-intent journal as before.

The schedule binds to the enrolled account, pinned Vault and role mapping.
A changed destination is not implicitly authorized by leaving the flag on
and restarting. Re-arm by starting once without the flag and then opting
in with the intended verified configuration. Off releases the schedule
binding, **not** the PUT intents. The schedule flag does not expose manual
HTTP controls, and there is no issuer of `QualifiedCreateScope` in the app.

## WebUI: saved Periodic schedule (default Off)

Use `obsidian-snapshot-app --state … --periodic-schedule-ui` to manage the
Periodic schedule in **Global System Settings → Periodic Notes · 定期実行設定**.
This is an alternative to the fixed-hourly `--periodic-notes` flag; specifying
both, or using a legacy `--config`, is rejected before opening the app.
It adds one hook to the existing timer even when dormant. It does not enable
any Run Once button, the one-click preview, B4, or another note job.

Click **設定を読み込む**, choose an action, JST anchor and interval, then
**設定を保存**. The initial row is `off`, `00:00`, `3600` seconds.

| Saved `mode` | What the next eligible timer tick can do |
| --- | --- |
| `off` | Nothing. No admission and no DAV. History and pending intents are retained. |
| `dry_run` | Read the current pair with `PeriodicPreview`, not a writer. Report both proposed actions or one fixed refusal. No create/append intent is installed, recovered or retired. |
| `on` | Start a fresh check of the current pair with the same create-only Job as Run Once. It does **not** use the preview as its input. No unconditional PUT, no rewriting a hand-edited file. |

The saved row records intent, **not authority**. Both active modes require a
consistent local enrollment/root/mapping and the full indexed-read proof. On
**also** requires a server-supplied create qualification for that source, DAV
container and root chain. Today's production `C=UNKNOWN` and lack of a create
issuer mean neither active mode can be selected there. A saved On opened
without authority shows `mode:on, effective_mode:off`. Off is still selectable.
A different valid source shows `rearm_required`, withholds the previous Vault's
history and must explicitly pass through Off before re-enabling. Starting
without `--periodic-schedule-ui` does not activate the saved row.

The first eligible tick after an active mode change or an enabled restart
reconciles **only today's Daily and this month's Monthly**. `next_due_at`
is the UTC eligibility instant, not confirmation that a worker started. Later
ticks follow the repeating JST wall-clock phase: an interval in whole minutes,
60–86,400 seconds, dividing the day exactly. Changing only cadence selects
the next strictly future phase slot; saving identical values does not reset
the timer or the revision. Missed slots are not replayed.

`GET /api/v1/periodic/settings` reads local state only. `POST` on that exact
route requires the existing matching Host/Origin, a one-use CSRF token and
exactly `revision, mode, anchor_local_time, interval_seconds`. The opaque
revision binds the controller instance, durable setting generation and
current local source. Concurrent changes, stale forms, or another Job holding
the fence do not authorize a save. An uncertain/lost response is not retried:
use **設定を読み込む** to see the committed value. Without the flag the asset
and card are absent; GET is 404 and POST is 405.

The settings table lives in the existing Snapshot DB. `periodic_note_runs`
adds nullable `mode`; scoped historical legacy attempts remain `legacy`,
not invented managed-mode runs. `last_attempted` includes trial proposals,
blocked or interrupted runs. `last_verified` includes **only an actual
confirmation of both roles in that scope**, with its original timestamp.
It is not a statement that the notes are still there. An interrupted run is
not a zero-effect receipt; rollback starts by stopping admissions and
reconciling unknown effects, not by deleting generated data.

```sh
pytest -q -s tests/test_periodic_schedule_app.py::test_served_settings_cycle_on_shared_timer
pytest -q tests/test_note_mode_settings.py tests/test_periodic_settings_http.py \
  tests/test_periodic_schedule_{app,binding,runtime}.py
node --test tests/periodic_settings.test.cjs
```

Observed in the served-script test (loopback dashboard, synthetic DOM,
existing scheduler, Unix-socket DAV, **not a real Vault**):

| Step | DAV methods |
| --- | --- |
| Settings reads/saves, including a deliberately lost successful POST response and explicit GET | none |
| Off tick | none |
| Dry-run, both notes missing | 29 PROPFIND, 2 template GET |
| On, both still missing | 138 PROPFIND, 4 GET, 3 MKCOL, 2 conditional PUTs (one per note), including stable readback |
| Back to Dry-run after deleting Daily and hand-editing Monthly | 41 PROPFIND, 1 template GET; Daily proposed, Monthly preserved; previous `last_verified` and intent DB unchanged |

A separate process-exit test kills the real On worker after Daily's PUT but
before readback. Reopening without create qualification cannot run the saved
On; a subsequent Dry-run reports an unresolved create without *any* DAV call
or change to the pending intent. The settings route cannot disable or replace
a worker while a write is in flight.

### Source-bound schedule history

`status()` distinguishes the latest scheduled attempt (`last_run`) from the
latest confirmed observation (`last_confirmed`). For Periodic this timestamp
is recorded only after both role outcomes have been checked and belongs to
that run, not the time a browser later reads the status. A later partial
pair remains visible as incomplete without refreshing the previous success.
Neither field asserts that a user has not subsequently changed a note.

All three note jobs compare the live **local** account/root/role binding
with their launch binding before and after selecting history. A changed or
unreadable binding hides the old receipts immediately, even before a tick
or restart. If this process has actually refused its latest scheduled
admission for that reason, it can report just `status: source_unavailable`,
without the old source's dates, counts or role outcomes. A requested
cadence is not authority to write into a new scope. These are internal Job
status methods; this change adds no HTTP route or settings mutation.

On reopen, hashing the pin's path/chain **alone** is not sufficient: a
restored connection can name Vault B while the activation still describes
Vault A. Both manual and scheduled bindings use the writer's local
`PinnedNoteVault` consistency check before reconstructing the stable digest.
A mismatched saved folder, activation account, instance or role pin grants
neither an old receipt nor a new dispatch. No DAV probe or credential digest
is published, and valid stable scope hashes keep their original encoding.

The earlier `periodic_note_runs` table did not store a per-run scope.
When opening an enabled schedule the app adds nullable `scope`, `reason`
and `confirmed_at` columns in the existing private DB. No row is deleted,
assigned to the currently enrolled Vault, or given a retrospective
confirmation timestamp. Old-style inserts remain compatible, but such
unattributed history is never a current-source receipt. Re-arming or
disabling a schedule does not alter old effects or manual request IDs.

```sh
pytest -q -s tests/test_schedule_receipt_scope.py
```

The isolated two-root test activates a different #303 root in the same
account without changing any role names. It checks that A's two confirmed
creates disappear from B's view, that reading status does not contact DAV,
and that B's *own* first tick reports two preserved files, not two creates.

## WebUI: Periodic Run Once (default Off)

On the fresh `--state` app, `--periodic-run-once` adds **Periodic Notes ·
一度だけ実行** to **Global System Settings**. Run Once submits today's
Daily and this month's Monthly to the **same `PeriodicNotesJob`** as the
scheduler. It does not start the scheduler hook, change B4, choose a
historical date, or add a new DAV transport/authority. Absent create
qualification, the original restricted reader may inspect these two
destinations; it still cannot create a directory or a note.

`POST /api/v1/periodic/runs` accepts only `{"request_id":"<32 lowercase hex digits>"}`.
On first admission the server binds the ID to the JST civil date and its
enrolled scope before dispatch (`202 accepted`). A duplicate in the same
scope returns `200 replayed`; `GET /api/v1/periodic/requests/<id>` returns the
local receipt. No DAV reads or writes on either replay path. Origin, one-use
CSRF, source binding, non-recycled request keys and tab recovery match
[Recurring Run Once](recurring-task-occurrences.md#webui-recurring-run-once-default-off);
the three features use separate bindings and receipts.

The public receipt has `request_id`, `date_jst`, `status`, `reason`,
`daily`, and `monthly`. `confirmed` requires a confirmed observation for
**both** roles. `preserved` is not a new write; `reconciled` is a match to
an earlier intent, not proof this request created the note. For an
`incomplete` pair, the role fields retain verified effects and distinguish
`not_attempted` from `unconfirmed`. For example, crossing JST midnight
after a verified Daily does not start the old Monthly or undo the Daily.
The receipt gives a fixed refusal/diagnostic code, not paths or provider text.

For `queued`, `running` and `interrupted` **both role fields are null**:
the pair's final receipt has not been committed. This does not establish
that neither write took place. Killing the process after the Daily PUT,
between the roles, or after the Monthly PUT must not turn a duplicate
into “finish the missing role.” Independent per-role intents continue to
govern readback on a separately admitted run. Keep both private databases;
deleting state or restoring an old backup is outside the replay guarantee.

```sh
pytest -q -s tests/test_periodic_run_once_http.py::test_pair_once_even_after_deletion_and_next_month_restart
pytest -q tests/test_periodic_run_once_http.py tests/test_periodic_request_receipts.py tests/test_note_run_once_app.py
node --test tests/periodic_run_once.test.cjs
```

The isolated DAV recorded **one PUT per note**, each with the create and
parent guards followed by matching readback. With missing date directories:

```text
{"periodic_dav_methods": {"PROPFIND": 138, "GET": 4, "MKCOL": 3, "PUT": 2}, "additional_dav_calls": {"during_monthly": 0, "after_delete": 0, "next_month_restart": 0}}
```

These replays include the interval when Daily exists but Monthly's PUT is
still held, the deletion of both files after completion, and a newly spawned
server process on the next JST month. The served-panel test separately
simulates losing the 202 and restoring a tab; lookup and deliberate same-ID
resubmission preserve a deleted Daily and a human-edited Monthly.

## B4: ensure the selected Daily, then update only Project Progress

The fresh app's `--daily-publish` path re-admits the Standard CAS preview,
then passes its **selected JST date** to `ensure_periodic_note`. It never
recalculates yesterday at publication time or creates a Monthly for B4.
Both requests must resolve to the same enrolled Vault, mapped Daily folder
and note. An unpinned or legacy-only setup cannot pass this prerequisite.

Only `preserved`, `created_verified` or `reconciled` can reach the section
writer. Its initial GET uses the observed file's strong ETag and checks the
whole-note digest when one was verified. The section writer still validates
the `daily-review` frontmatter and unique H1. Its conditional PUT includes
`If-Match` and the witnessed parent condition; success requires matching
readback (or an exact no-op). There is no fallback PUT.

If the prerequisite fails, B4 keeps the preview and records `publish_failed`
with `daily_note_conflict` or `daily_note_unconfirmed`, **without a section
write**. This does not imply the preceding create had no effect. The local
Job fence admits only the running B4 worker's own publication stage; other
active Jobs still block it. The normal configuration-change fence remains
unchanged. Without the publication flag the Job remains preview-only; the
flag is **not** provider create qualification.

The regression suite uses a disposable HTTP DAV fixture over private Unix
sockets, plus a `127.0.0.1` TCP test of conditional PUT/412/GET:

```sh
pytest -q tests/test_periodic_note_create.py tests/test_periodic_create_journal.py \
  tests/test_periodic_notes.py tests/test_303_v1b2_dav_transport.py
pytest -q tests/test_b4_periodic_handoff.py tests/test_b4_publication_fence.py
pytest -q tests/test_periodic_job_dav.py tests/test_periodic_job_runtime.py
```

These tests are not Nextcloud qualification or a rollout. [Recurring saved
schedule settings](recurring-task-occurrences.md#webui-saved-recurring-schedule-default-off)
and [Subscription saved schedule settings](subscription-posting-plans.md#webui-saved-subscription-schedule-default-off)
are independent. Core client cutover remains separate. Subscription's
[explicit-month manual Run Once](subscription-posting-plans.md#webui-run-once-for-a-selected-month-default-off)
does not enable Periodic Notes. The independent
[`--recurring-tasks` Job](recurring-task-occurrences.md#in-app-recurring-job-default-off)
rechecks the complete indexed registry and preserves existing Tasks. The
[Recurring manual panel](recurring-task-occurrences.md#webui-recurring-run-once-default-off)
shares that Job but does not start its schedule. The
[Subscription Job](subscription-posting-plans.md#in-app-subscription-schedule-default-off)
can run on the same scheduler with `--subscriptions`, using a separate
binding and receipt. It rechecks the ensured Monthly and its posted keys.
The server flags do not change device Startup. The [separate `periodic` and
`all` Core source profiles](startup-client-cutover.md#pinned-startup-profiles)
remove the unattended pair generator without changing ordinary manual Task
creation. A later client sync can still report a conflict.
