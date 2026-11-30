# Recurring Tasks: read definitions, plan Task v3, and conditionally create one occurrence (#596)

`plan_recurring_occurrences(definition, *, today)` is a pure calculation for
**one** already-parsed definition. Pass the JST civil date as a Python `date`;
the planner never consults the host clock. It returns a chronological tuple
of `date`s, not Task files, destinations, a Job receipt, or permission to write.

The calculation follows the generation window in [Core `b447e0c`'s
`recurring_task_utils.js`](https://github.com/upiscium/ObsidianCore/blob/b447e0cdedaf44333a2655eff312f4785edd1efa/98-System/01-script/recurring_task_utils.js),
**not** the longer UI preview (`nextOccurrences`):

| Rule | Meaning |
| --- | --- |
| Window | Only literal `enabled: true` produces dates. Include **today through today + `lookahead_days`**, inclusive (default 7, range 0–90). Never emit a date before `anchor`. |
| Daily | Every `interval` days from the anchor (default 1, range 1–365). |
| Weekly | Without `weekdays`, every `7 × interval` days from the anchor. With `weekdays`, count whole **Monday-based weeks** from the anchor's week, then select ISO weekdays 1–7. |
| Monthly | Count months from the anchor month. Without an ordinal rule, use the same day number: February has **no** occurrence for a 31st anchor. Do not round down. |
| Ordinal monthly | `month_week` and `month_weekday` must appear together. `5` skips months without a fifth such weekday; `"last"` selects the fourth or fifth, whichever is last. |

The input is plain frontmatter data with `type: recurring-task`, a Core UID
(`rct_…`) and a nonempty title. Numeric interval, lookahead and offset fields
also accept quoted decimal integers; weekday/ordinal selectors require actual
numbers or the literal `"last"`. A malformed explicit selector is an error,
not a request for the legacy schedule. The API does not emulate JS object,
boolean or arbitrary string coercions for numeric fields. Offsets are range
checked but do not move occurrence dates.

## Batch plan

`plan_recurring_tasks(definitions, *, today, task_template)` takes an
in-memory snapshot mapping full `02-Task/Recurring/…/*.md` definition paths
(including files directly under `Recurring/`) to parsed frontmatter. Supply
the Task template as **bytes**, from the pinned Core
[`task-note-template.md`](https://github.com/upiscium/ObsidianCore/blob/b447e0cdedaf44333a2655eff312f4785edd1efa/98-System/03-template/01-note/task-note-template.md).
It returns a tuple of proposals sorted by logical destination path, or raises
`RecurringPlanError` **without returning a partial plan**.

- Check normalized UIDs across **all** supplied definitions before selecting
  occurrences. Even a disabled, future or differently scheduled definition
  cannot share an identity. Refuse case-only UID variants and ambiguous
  source paths as well; never pick the first file encountered. This refusal
  is an Automation safeguard, not a claim that Core detects duplicate UIDs.
- The filename uses the **occurrence**, not today's date or the title:
  `02-Task/YYYY/MM/YYYYMMDD-R-<uid>.md`. `created` is the supplied JST date.
  `start` is blank unless an offset is specified; `due` defaults to the
  occurrence. Signed offsets are relative to the occurrence. Refuse a
  proposed Start later than Due.
- Render the fourteen Task v3 frontmatter fields in Core order and preserve
  the reviewed template body (including embedded blocks and trailing LF).
  Preserve the definition's workspace/project strings rather than resolving
  or rewriting those links. `source` uses the **full Vault-relative
  wikilink + definition basename alias** used by Core's synthetic generator
  contract. For example: `[[02-Task/Recurring/Review/原本 名|原本 名]]`.
  Client-specific shortest links, relative links and Markdown-link settings
  are not inferred or qualified by this comparison.
- Bound each batch to 512 definitions, 2,048 proposed Tasks and 8 MiB of
  rendered content. Exceeding a bound is an error, never silent truncation.
  A proposal contains UTF-8 bytes; it is not proof the destination is absent.

Example: with `today=2024-02-28`, `uid=rct_leap-1`, occurrence `2024-02-29`,
Start offset `-2` and Due offset `+1`, the proposal is
`02-Task/2024/02/20240229-R-rct_leap-1.md` with `created: 2024-02-28`,
`start: 2024-02-27` and `due: 2024-03-01`.

## Reproduce the comparison

```sh
# Normal tests: offline, synthetic inputs, no Node or Core checkout needed.
pytest -q tests/test_recurring_occurrences.py tests/test_recurring_task_plans.py

# Development-only oracle: fetch exactly two public, revision-pinned blobs
# in memory, verify their SHA-256, then compare Core and Python on each case.
node tools/check_recurring_occurrences.mjs --fetch
# End-to-end byte comparison with the actual pinned generator on in-memory files.
node tools/check_recurring_task_plans.mjs --fetch
# Or, offline with a public Core source checkout containing the pinned bytes:
node tools/check_recurring_occurrences.mjs --core-dir /path/to/ObsidianCore
node tools/check_recurring_task_plans.mjs --core-dir /path/to/ObsidianCore
```

The occurrence checker compares the **entire ordered date array** to
`occurrencesInWindow(normalizeDefinition(raw), today)` for each golden case
and for a deterministic matrix of anchors, intervals and horizons. The Task
checker verifies five SHA-256 pins (generator, three helpers and template)
before running the Core generator against a synthetic in-memory Vault, with
a fixed clock and full-path link policy. It compares paths, Start/Due and
the **entire UTF-8 file**, not just selected fields or headings. Neither
checker runs user Vault scripts; the Python runtime has no dependency on JS,
Node, GitHub or the checkers.

## Read-only discovery

`discover_recurring_tasks(store, fence, *, today)` is an internal reader. It
accepts a JST date, not a URL, a caller's file list or an upload destination.
It requires an enrolled #303 account, its finalized `activated`/`rolled_back`
root ID chain, and the matching #584 mapping (or its defaults). `02-Task`
is a dedicated scope, not a seventh configurable role. It may not overlap a
mapped role. Under the local Job fence it:

1. Walks the pinned root and recursively lists the **existing**
   `02-Task/Recurring/`. At each directory, compare the `Depth:0` self row
   and both `nc:contained-file-count` / `nc:contained-folder-count` with
   `Depth:1`: exactly one matching parent and the correct number and kinds
   of direct children. Reject ambiguous names, duplicate IDs, a changed
   chain, or entering a second share. A 403, 404, continued page, or missing
   count is not an empty registry.
2. Reads Markdown with a strong `If-Match`; checks the returned ETag, media
   type and whole body. Only `PROPFIND` and `GET` are used. The inventory
   transport requires a single `Content-Length`; a short, chunked,
   close-delimited, compressed, partial or redirected response is not
   evidence. No long-lived mirror, SQLite intent or remote write is made.
3. Parses bounded UTF-8 Core flat frontmatter, not arbitrary YAML. A plain
   note is not a definition. Unrecognized or ambiguous syntax in a registry
   note blocks the batch rather than silently skipping a possible UID.
   The reviewed Task template is read from the verified System folder for
   enabled definitions. Recheck every cached directory and the local source
   **before calling** `plan_recurring_tasks`.
4. Classifies **all** planned destinations, then repeats the checkpoint
   including the destination paths before returning anything:

   | Observation | Meaning |
   | --- | --- |
   | `absent` | A counted, verified parent listing lacks the member, or lacks the required year/month directory. |
   | `existing_task` | A regular Markdown file with confirmed top-level `type: task`. Keep the user's content regardless of title, status or byte equality to the plan. |
   | `conflict` | A non-directory date component, directory at the filename, or complete file whose metadata cannot confirm a Task. |

`ready` returns only `absent` Tasks as candidates. A confirmed conflict
returns the classifications but **zero** candidates for the entire batch.
An incomplete/changed/unreadable view, invalid definition or duplicate UID
returns `blocked`, **no classifications, no candidates and no definition
count**. Exceeding a budget also blocks; there is no truncated success.
Bounds include 128 listed directories, 8,192 child rows across distinct
directories, 4,096 requests, 64 KiB per Markdown file and 16 MiB total
response bodies. The #303 walk's elapsed-time and per-request budgets apply.

**What “complete” means:** the authenticated provider's **authorized index**,
not unscanned storage. Counts, repeated listings, ETags and the local fence
can detect inconsistencies; they do not create a remote snapshot or lock out
other clients. All six `ProviderProof` gates A/I/X/L/**C**/R must already
be `VERIFIED`. In particular the real [gate register](oa303-p3-coherence-feasibility-adr.md#gate-register-mirrored-in-current_provider_proof-verified-only-under-the-owner-criterion)
has `C=UNKNOWN`: the default reader refuses **before any network call**.

```sh
pytest -q tests/test_recurring_frontmatter.py tests/test_recurring_inventory.py
```

The tests use an isolated HTTP fixture and a synthetic qualified provider.
To **recheck** a ready result, call the same reader with `previous=result`.
It opens a new verified view, rereads the registry and template, and compares
an internal digest of the civil date, account/root/mapping, selected member
IDs and the ETags and hashes of the input files. Even changing only a
definition's body, recreating it at the same name, or disabling it with the
same UID invalidates the old observation. No previous path, proposed bytes
or claim of absence is used as input to the new plan. A Task created in the
meantime is classified afresh instead of being an instruction to overwrite.

This is **read-time** revalidation, not a reservation of the observed state
through a future PUT. Only the separate create path below can request a
mutation. The Daily/Monthly scheduler does not run either path.

## Create one occurrence (internal, disabled by default)

`ensure_recurring_task(store, fence, RecurringTarget(uid, occurrence), *, today, ...)`
accepts a logical UID and civil date, **not** a DAV path, body or write-ready
preview. With the Job fence held, it reads the complete batch, then independently
rereads and replans **before each** year/month `MKCOL` or note `PUT`. The
original definition/template digest and already observed directory identities
must still match. A conflict elsewhere in the current batch also stops a new
create. A complete existing canonical Task is preserved, including hand edits.
Missing Vault, Task root or registry folders are never created.

Both requests carry `If-None-Match: *` and **one** tagged WebDAV `If` condition
on the immediate parent's strong ETag. The tag comes from the listing that
proved absence. A final checkpoint rechecks the inputs and destination; a
clock check vetoes sending after the selected JST day. A normal parent ETag
does **not** protect against a simultaneous edit to a definition elsewhere.
The separate, account/root-bound `QualifiedRecurringCreateScope` therefore
requires a provider that enforces both headers atomically and invalidates
that **same parent validator** on every relevant indexed change, including
membership, input bytes, ancestors, permissions and A→B→A changes. Two
separately tagged resources in a WebDAV `If` header are alternatives, **not**
a cross-resource AND ([RFC 4918 §10.4.3](https://www.rfc-editor.org/rfc/rfc4918#section-10.4.3)).
Neither an ordinary Nextcloud ETag, a Daily/Monthly create qualification,
nor the read-only `ProviderProof` establishes this stronger contract.

Before the single note PUT, the creator commits an intent in the existing
private `periodic-create.sqlite3`. Its key uses a separate Recurring namespace,
a hash of the case-folded UID and the occurrence date. It records scope and
intended-content digests and a nonce, not the Task body. After a 201, 412,
5xx or lost response it checks the actual destination:

| Result | What was established |
| --- | --- |
| `created_verified` | 201 **and** a complete `GET` with matching strong ETag, intended bytes, and stable ancestry/file identity on recheck. |
| `reconciled` | The same bytes and identity were observed after an ambiguous response, 412 or restart. No claim about who created the file. |
| `conflict` / `unconfirmed` | A different file, absence, scope change or unverifiable readback. A pending intent is **not** cleared or resent. |

When a slot is pending, a later invocation only reconciles it. Turning
creation off performs no I/O; `reconcile_recurring_task(...)` provides
explicit recovery without any create authority even after the source is
disabled. A crash after arming but before sending can therefore leave an
absent note and a pending slot. Do not time out the intent or replay the
PUT. No overwrite, compensating DELETE or permanent skip/tombstone is
added. If a successfully verified Task is later deleted, a **new** complete
plan may create it again while its definition and generation window allow it.

```sh
pytest -q tests/test_recurring_task_create.py tests/test_recurring_create_dav.py \
  tests/test_recurring_create_journal.py
```

## WebUI: saved Recurring schedule (default Off)

`obsidian-snapshot-app --state … --recurring-schedule-ui` adds the **Recurring ·
定期作成設定** card to Global System Settings. This flag is an alternative to
`--recurring-tasks`, not another scheduler. It can coexist with the independent
Periodic settings, or with a separately enabled Recurring Run Once button.
Neither button nor WebUI flag issues a provider qualification.

Click **設定を読み込む** to see the saved and effective modes, next eligibility
instant and past receipts. Select Off, Dry-run or On, a JST wall-clock anchor
and an interval, then save explicitly. This uses the same [local settings
and stale-form contract](startup-periodic-notes.md#webui-saved-periodic-schedule-default-off)
but its own `GET/POST /api/v1/recurring/settings`, settings generation and
admitted scope. A Periodic form/revision or Periodic create qualification cannot
enable the Recurring writer. Starting without the management flag does not
activate the saved row. A changed account/root/mapping requires explicit Off
before rearming. Off does not clear a pending intent or any past receipt.

| Mode | What the scheduler does |
| --- | --- |
| Off | Initially selected; no admission or network I/O. |
| Dry-run | Check the complete counted registry and all eligible destinations with the existing read-only discovery. A verified pair of **counts** (`candidates`, `existing`) does not assert a creation, reservation, or completed current batch. A missing target under a nonwritable parent is not a create proposal. No mutation or writable journal is opened. |
| On | Independently recheck the scope and run the original bounded `run_recurring_batch`. This requires both a full provider read proof and a matching `QualifiedRecurringCreateScope`. No preview bytes/paths are passed to it, and it still dispatches at most eight occurrences. |

An unresolved task intent **from any date** vetoes the preview before DAV I/O.
The read-only observer only tests `role GLOB 'recurring:*'`, on the existing
private rollback-journal DB if present; an orphan sidecar, unsafe DB generation,
or an unreadable schema blocks trial rather than implying no intent. It never
recovers the old Task. Changing a definition, the source binding, journal or
JST day during discovery does not release partial counts. Unlike Daily/Monthly,
classifying a preexisting Task **does** require a bounded GET to check its type;
the Task text, UID, source path, template and amounts never appear in this DTO.

In `last_attempted`, a trial has null `planned`, `preserved`, `created`,
`reconciled` and `confirmed_at`. A real partial/limited result may have
verified individual counts but is **not** `last_verified`. A `complete`
confirmation refers to the admitted current batch. `recovery_only` confirms
only the reconciled past intents, never today's batch. Scheduled Dry-run
does not change either confirmation after hand edits or deletion. A later
qualified **On** tick may regenerate an eligible missing occurrence under the
existing Core contract.

```sh
pytest -q -s tests/test_recurring_schedule_app.py::test_both_settings_panels_one_timer_real_only_for_qualified_recurring_on
pytest -q tests/test_recurring_preview.py tests/test_recurring_schedule_app.py tests/test_preview_pending.py
node --test tests/periodic_settings.test.cjs tests/recurring_settings.test.cjs
```

Measured with the actual served scripts (synthetic DOM), real Snapshot timer,
disposable Unix-socket DAV, one definition and existing date directories:

| Step | PROPFIND | GET | PUT |
| --- | ---: | ---: | ---: |
| Settings GET/POST, including a lost response followed by explicit GET; Off tick | 0 | 0 | 0 |
| Missing Task, Dry-run | 58 | 2 | 0 |
| Missing Task, qualified On | 216 | 7 | 1 |
| Hand-edited Task, Dry-run | 58 | 3 | 0 |
| Deleted Task, next JST day, Dry-run | 54 | 2 | 0 |

The one PUT was guarded and read back. Periodic remained Off throughout. This
is not qualification of production Nextcloud or retirement of a client-side
Writer.

## In-app Recurring Job (default Off)

`obsidian-snapshot-app --state … --recurring-tasks` registers a separate
startup/whole-hour JST hook with the existing Snapshot scheduler. It does
not enable Periodic Notes, Subscription, B4, or a second daemon. It uses
the same Dashboard Job fence and a separate launch binding, not the
Subscription writer's qualification. A busy admission is deferred for at
most five minutes or until the next hour. A restart chooses **today**; it
never replays the queued date or backfills every missed occurrence.

1. If there are unresolved Recurring intents, this pass is **readback only**.
   The journal contains a hashed UID and occurrence date, not a plaintext
   destination to open. Inspect at most eight intents. For a date from
   yesterday through today + 90 days, inspect just the corresponding verified
   `02-Task/YYYY/MM` listing. Match the canonical filename's date and UID
   hash, then require the original intent (including its nonce), scope and
   complete file bytes. This works even when the definition has since been
   removed. No registry, template, FX source or create transport is needed.
   `recovery_only` does **not** say today's batch has been checked.
2. An absent file, changed scope, or different contents do not resolve an
   intent. An older/out-of-range unresolved intent pauses automatic Recurring
   work rather than starting a historical scan; the explicit typed
   `reconcile_recurring_task` entry remains available for read-only
   investigation. No timeout-based retirement, retry or compensating delete.
   Periodic Notes and Subscription are not disabled by this refusal.
3. With no pending intent, check the qualified create scope, collect a full
   current inventory, then re-admit each missing logical UID/occurrence with
   the single-target writer. At most eight targets may be dispatched per tick.
   Do not start another target after the 45-second dispatch budget or after
   the selected civil day changes. An already-started operation and its
   readback can finish later. `limited` means **not done**: the next tick
   computes a new inventory instead of resuming cached paths/bytes.
4. `RecurringJob.status()` reports separate last-attempt and last-confirmed
   receipts for the bound source. Counts distinguish previously existing
   Tasks, creates with 201 + readback, and reconciliations with no writer
   attribution. A stopped batch can report an earlier verified create;
   it does not turn the rest of the batch green. `complete` describes the
   targets individually checked, not an atomic snapshot of the Vault.
   Dates, counts and fixed reason codes only; no UID, Task path or body.

```sh
pytest -q tests/test_recurring_batch.py tests/test_recurring_pending.py \
  tests/test_recurring_job_receipts.py tests/test_recurring_job_runtime.py
```

Tests run the shared scheduler with a failing Subscription FX source and
verify the independent Task effect. They also exit a real worker process
immediately before/after its Task PUT and restart after JST midnight with
the definition removed. The fixture models the required provider; it does
not qualify a real Nextcloud instance.

## WebUI: Recurring Run Once (default Off)

Start the fresh app with `--state … --recurring-run-once`. In **Global System
Settings → Recurring · 手動一括実行**, enter or generate a request ID and click
**Run Once**. The server selects the JST date **on first admission**, not at
page load, lookup or replay. The manual flag does not enable the
`--recurring-tasks` schedule; the schedule alone does not expose the panel.
Both modes use **one `RecurringJob`**, its worker slot, Dashboard fence and
`run_recurring_batch`. There is no second Task writer or weaker proof gate.

| Operation | Contract |
| --- | --- |
| `POST /api/v1/recurring/runs` | Exactly `{"request_id":"<32 lowercase hex digits>"}`. Existing Host/Origin and fresh, single-use CSRF checks also apply to duplicates. No client-specified date, UID, path, note bytes or qualification. `202 accepted` means the ID and date were committed, **not** that a Task exists. |
| Same ID, same enrolled scope | `200 replayed` with its historical receipt. Local source check and SQLite read, **no** worker, DAV reads, intent recovery or new PUT. The receipt remains bound to its original day after JST midnight, a restart, or a human deleting the Task. |
| `GET /api/v1/recurring/requests/<id>` | The same local receipt, including while the writer is inside PUT. `404` is not proof that an effect never happened. When the manual flag is Off there is no panel/adapter; lookup returns 404 and POST returns 405. |
| New ID while busy / at capacity | `409 jobs_busy` / `409 receipt_capacity`, not a second admission. The 16,384-key limit is per feature: no eviction or reuse. Rearming the manual binding for another scope hides the prior scope's receipts; reusing its ID gives `409 request_conflict`. |

The only public fields are `request_id`, `date_jst`, `status`, `reason`,
`planned`, `preserved`, `created`, and `reconciled`. The last four are
**null** when queued, running or interrupted. `complete` requires every
planned Task to be accounted for. `recovery_only` has no new inventory:
it reports readbacks of earlier intents, **not** completion of today's
work. Partial or uncertain outcomes never establish a complete batch.
These are historical observations, not the current number of Tasks still in the Vault.

Keep the private Snapshot DB (including its WAL) **and** the independent
create-intent journal. Under Snapshot's process lock, a crash leaves a
queued/running ID `interrupted` on reopen; even when the server actually
created the Task, this ID cannot dispatch again. A *different* explicit run
can reconcile a pending intent under the normal proof gates. With no pending
intent, a new current plan can legitimately recreate a deleted Task. Rolling
back or deleting local state is outside this idempotency guarantee.

The tab stores only the ID and the server-assigned date (initially null);
reload never submits. If the admission response is lost, use **同じIDで結果を照会**,
not a new ID. The Subscription panel keeps its separate key and explicit
target month.

### Reproduce the replay checks

```sh
pytest -q -s tests/test_recurring_run_once_http.py::test_http_run_once_is_durable_replay_and_never_repeats_dav
pytest -q tests/test_recurring_run_once_http.py tests/test_recurring_request_recovery.py \
  tests/test_note_run_once_app.py tests/test_subscription_{run_once_http,request_recovery}.py
node --test tests/{recurring,subscription}_run_once.test.cjs
```

Observed on a one-Task fixture, with the year/month directories already present:

```text
{"dav_methods": {"PROPFIND": 216, "GET": 7, "PUT": 1}, "additional_dav_calls": {"in_flight": 0, "after_edit": 0, "after_delete": 0, "after_restart": 0}, "date_jst": "2024-02-29"}
```

The fixture stops the **actual create PUT** after logging it and before
applying it. Same-ID POST and GET return `running` before the test releases
that PUT. It checks `If-None-Match: *`, the single parent `If` condition and
a subsequent strong-ETag readback. After a manual edit and then deletion,
POST and GET still return `complete` (`planned=1, preserved=0, created=1,
reconciled=0`). A fresh server **process** on `2024-03-01` reopens the same
state and returns the unchanged Feb 29 receipt; the Task stays deleted.
Separate tests exit workers at four admission/effect boundaries. A second
end-to-end test uses the **served** panel scripts: loses the initial 202,
clicks with the same ID from another tab during PUT, reloads for explicit
lookup, and resubmits after deletion and from the restarted server. Only
the tab/DOM, browser Origin header and delivery of the first response
are simulated; the loopback Dashboard and Unix-socket DAV are real HTTP.
No real Vault, credentials, PC/Android client or production issuer is involved.
