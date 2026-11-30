# Subscription postings: plan and conditionally append to an existing Monthly (#596)

`plan_subscription_postings(definitions, *, today, monthly_content, automatic=True,
target_month=None, quote=None)` is a calculation. Supply parsed definitions
keyed by full `96-Global/00-subscription/…/*.md` paths, **existing** Monthly
bytes, and a JST civil `date`. It returns the logical Monthly path, a tuple of
new `subscription_id@YYYY-MM` keys and the complete proposed bytes. It does
not observe a Vault, obtain an FX quote, create a Monthly, or issue a PUT.

- Automatic mode considers **only today's month** and billing dates through
  today. Manual mode requires an explicit `YYYY-MM` (the server has no active
  editor tab) and does not impose today's billing-day cutoff. Both check the
  start month, monthly/yearly/N-month cycle and billing day, clamping a 29th,
  30th or 31st to the last day of a short month.
- Check IDs across **all** definitions, including disabled ones, and validate
  every enabled definition before selecting work. Missing historical
  `currency`, `billing_day` and `exchange_rate_mode` mean JPY, day 1 and
  manual respectively. A present but blank value is not the same as absent.
  An empty registry is a no-op in automatic mode, an error in manual mode.
- Read the inline `subscription_key` fields throughout the supplied Monthly,
  not a Job history. An already posted expense is neither appended nor
  revalued. Only an unposted, due USD entry in **auto FX mode** needs a
  supplied USD/JPY quote (also on a manual run). Require a positive numeric
  rate and a valid reference date from today through seven days ago.
  Freeze the rate, basis, source and date into the proposed line. Manual USD
  uses its definition's rate and `manual_estimate`. JPY does not need FX.
- Compute USD conversion using **integer cents and a base-10 rate ratio**;
  round the product *up* to whole yen, never a binary-float approximation.
  JPY amounts are not rounded down. Bound supported numbers to safe,
  round-tripping decimal inputs; refuse excess precision or unsupported
  inputs rather than approximating someone's expense.
- Insert in stable definition-path order under `# 今月の支出` of the matching
  `type: monthly-review`, `target_month` note. Preserve the other text, its
  existing inline fields and its uniform LF/CRLF style. A duplicate or
  malformed key, ambiguous expense heading, invalid batch or bad required
  quote never produces partial proposed bytes. Unsupported YAML/ambiguous
  markup, mixed line endings, and oversized inputs refuse rather than being
  reformatted. Limit: 512 definitions and 2 MiB for the original/resulting
  Monthly.

## Conditional writer

`post_subscriptions(store, fence, *, today, ...)` is an internal, default-Off
writer. Unlike the pure planner, it **does not accept definitions, a DAV URL,
Monthly bytes or a proposed update**. The input for a manual run is a month
label, not a file path. A separately ensured Monthly must already exist:
the writer never creates or deletes a note or folder.

1. Under the Job fence, verify the enrolled #303 account, active Vault
   root/identity chain and #584 role mapping. The fixed registry and Monthly
   scopes may not overlap a mapped role. Collect the complete registry with
   counted directory listings and strong-ETag GETs. An unreadable definition,
   duplicate ID or incomplete registry is not an empty batch.
2. Before updating, independently reopen the registry and Monthly. Require the
   same registry digest and Monthly file/ancestry identity. **The Monthly text
   can change**: replan from its latest full body and keys. Keep hand edits and
   omit any newly posted key rather than revaluing it. If an unposted, due USD
   auto-rate entry needs a quote, ask the injected server-side quote source
   once and repeat the reads after it returns. Invalid FX blocks the whole batch.
3. Reserve one private SQLite intent per month *before* the single PUT. Store
   scope, before/after content digests, hashes of the intended keys and full
   expense lines, and a nonce. No note text, amounts, plaintext IDs or second
   ledger. Recheck the view and JST date. Send the **strong file `If-Match`
   from the final read** and **one** tagged `If` on its verified parent. The
   server must enforce both atomically, retain the updated file's identity,
   and invalidate the parent validator on all relevant registry/namespace
   changes, including ABA. Ordinary folder ETags or create qualifications do
   not establish this.
4. Read the same Monthly with its current strong ETag. Recheck its ancestor
   and share identities, file ID and version **after** the complete GET.

| Result | Evidence |
| --- | --- |
| `unchanged` | Nothing due and unposted in the observed input. No PUT; no FX lookup for already posted entries. |
| `posted_verified` | HTTP 200/204 **and** a stable readback matching the entire proposed Monthly. |
| `reconciled` | Matching bytes after a lost response, restart or conflict; or all intended **exact expense lines** observed once in the expense section despite other edits. This does not identify who posted them. |
| `precondition_failed` | This invocation received 412 **and** observed all intended keys absent in a valid, stable Monthly. Retire that refused intent; only a **new run** may replan from the current file. |
| `conflict` / `unconfirmed` | Partial, different, misplaced, absent after an ambiguous PUT, changing or unreadable evidence. Never overwrite, replay, mark paid or silently discard the pending intent. |

Key-only matches, edited amounts/FX, duplicate keys and lines in a code
block or another section cannot confirm payment. Unsupported boundaries
(such as display math and Setext H1) are refused rather than guessed.
`reconcile_subscription_posting(store, fence, month, ...)` is read-only at
the DAV edge; it needs neither a writer nor an FX source. A crash just
before dispatch may leave the original Monthly and a pending slot. Unlike
a witnessed 412, that is not sufficient to retire the intent or send a
second PUT. There is no fallback upload or compensating DELETE.

## In-app Subscription schedule (default Off)

The fresh `obsidian-snapshot-app --state …` has an independent
`--subscriptions` flag. Its hook runs on the existing scheduler at startup
and on whole hours in JST, including midnight. It does **not** enable B2,
B4 or the Periodic Notes schedule. `sync_current_subscriptions` is the
worker for the current month only. Manual Sync still requires its own explicit
request and month selection; there is no automatic catch-up of historical
months. A delayed or restarted worker does not replay an old scheduler slot.

- The Job checks the existing enrolled scope and launch binding. Before
  starting any new work it needs the full inventory proof and a matching
  `QualifiedSubscriptionScope`. A pending posting for this month takes
  readback **before** any Monthly-ensure, registry or FX call. A later
  independent Periodic Notes tick also refuses to recreate a missing
  Monthly with an unresolved posting.
- For new work, ensure just this Monthly under the same Job fence.
  Preservation of an existing file needs no create qualification. Otherwise
  creation needs its own `QualifiedCreateScope`, pinned template and
  verified readback. A conflict or unconfirmed create stops the append.
  Compare the same file ID, path, account, ancestor IDs and share boundary
  again in the billing view, **not** the create's ETag: billing must use the
  latest hand-edited text/keys/version of that file. No compensating DELETE
  if the append or FX lookup fails after a confirmed create.
- A due, unposted USD auto-rate item may call the pinned Core [Frankfurter
  v2 USD/JPY endpoint](https://api.frankfurter.dev/v2/rate/usd/jpy) once.
  Only a fixed unauthenticated HTTPS GET; no Vault fields in the request,
  proxy, redirect, alternate source, cache or manual fallback. The 4 KiB
  UTF-8 JSON must be length-framed and uncompressed. Unsupported framing,
  a lossy decimal, duplicate JSON keys, wrong pair, stale/future reference
  or an unavailable service blocks the whole batch. There is a 5-second
  response deadline; OS DNS/connect time is not a hard wall-clock bound.
  No egress is needed for already posted entries, JPY or manual rates.
- Local receipts are separate from both B2 runs and write-ahead intents.
  `SubscriptionJob.status()` distinguishes the last attempt from the last
  confirmed observation for the bound source. It records the civil date,
  Monthly and posting outcomes, bounded number of verified lines and a fixed
  reason—not account data, IDs, amounts or balances. `unchanged` confirms
  a check with **zero** newly posted entries. `reconciled` is a readback,
  not attribution of a new write. A failed attempt doesn't refresh the last
  confirmation. After a crash a queued/running receipt becomes interrupted;
  only the separate write-ahead intent controls remote recovery.

## WebUI: saved Subscription schedule (default Off)

`obsidian-snapshot-app --state … --subscription-schedule-ui` (instead of
`--subscriptions`) adds **Subscription · 定期購読設定** to Global System
Settings. Initial mode is Off. The server decides the **current JST month**
and bills only due entries; the saved form accepts **no selected month**.
Manual Sync for an explicitly selected month is a separate opt-in below.
All three note schedules can use the same timer with **independent** modes,
source-bound revisions, worker admissions and result histories. Opening
without the management flag does not activate that feature's saved setting.

The settings form uses only `GET/POST /api/v1/subscriptions/settings` and
the [existing explicit-load, single-use CSRF and CAS contract](startup-periodic-notes.md#webui-saved-periodic-schedule-default-off).
Saving or reading settings never fetches a Vault/FX quote or submits a
worker. Only a changed mode enables a current-period check at the next
scheduler wake; a pure cadence edit uses the next JST phase slot instead.

- **Off**: no scheduled admission or network contact. Existing notes,
  posting intents, request IDs and histories are retained.
- **Dry-run**: read the counted registry and the current Monthly with the
  read-only adapter. If the Monthly (or its year directory) is absent in a
  verified, writable parent, read exactly the reviewed template under the
  pinned System role. Run the existing planner against those rendered bytes,
  **not an empty or substitute ledger**. Existing Monthly keys are read from
  their actual file. For an unposted auto-USD entry only, the configured
  fixed FX source may be queried once; the read set, date, journal and
  binding are rechecked. An unavailable quote vetoes the whole trial. No
  Core script evaluation, MKCOL, PUT, journal creation or intent recovery.
- **On**: requires the indexed-read proof **and both server-internal
  qualifications** for this source: Monthly creation and Subscription
  append. Previously saved On without either is effectively Off, not a
  partial license. The existing `sync_current_subscriptions` path reopens its
  inputs, ensures one Monthly and conditionally appends to that same file.
  It never consumes trial output as an instruction to write.

A pending current-month create **or append** blocks trial before any DAV
or FX contact, including when an operator deleted the Monthly. An older
month's intent isn't touched. `preview_ready` publishes `target_month`,
`monthly_action` (`preserve` / `create_if_absent`) and `planned_count`.
It cannot supply a `posting`, `verified_count` or `confirmed_at`. A blocked
trial publishes neither a prerequisite plan nor a partial count. Outcomes
of a real run stay separate: `unchanged` is zero newly posted, `reconciled`
is a match to an earlier intent (not proof who wrote it), and a verified
append is `posted_verified`. A later trial does not refresh `last_verified`.
No amounts, subscription IDs, actual lines, FX values or Vault paths are
returned by the settings API.

```sh
pytest -q -s tests/test_subscription_schedule_app.py::test_three_schedules_one_timer_only_billing_activated
pytest -q tests/test_subscription_preview.py tests/test_subscription_schedule_app.py tests/test_preview_pending.py
node --test tests/periodic_settings.test.cjs tests/recurring_settings.test.cjs tests/subscription_settings.test.cjs
```

The served-script test mounted **all three** managed hooks in the fresh app,
enabled only Subscription, and kept both other settings/receipt tables
unchanged. One synthetic JPY entry was due; no real provider or FX was used:

| Step | PROPFIND | GET | MKCOL | PUT |
| --- | ---: | ---: | ---: | ---: |
| Settings actions (including a lost successful POST and explicit GET); Off tick | 0 | 0 | 0 | 0 |
| Dry-run with Monthly and year missing | 56 | 2 | 0 | 0 |
| On with both still missing | 159 | 7 | 1 | 2 |
| Dry-run after hand edit preserving the posted key | 44 | 2 | 0 | 0 |
| Dry-run after removing the posted key | 44 | 2 | 0 | 0 |

The two PUTs were **not** duplicate postings: one guarded create and one
distinct ETag-guarded append, followed by readback; the key occurred once.
Trials after the edits proposed zero and one entry respectively without
changing the user's Monthly or the earlier verified receipt.

## WebUI: Run Once for a selected month (default Off)

With the fresh app's **`--subscription-run-once`** flag, open **Global
System Settings → Subscription · 指定月の手動計上**. Select `YYYY-MM`, enter
or generate a request ID, and click **Run Once**. This flag neither starts
the hourly `--subscriptions` schedule nor qualifies a provider. The schedule
alone does not expose these controls. No additional account or service is
used.

Manual Sync uses the same Subscription Job, local Job fence, pinned source,
monthly posting intent, conditional PUT and readback as the writer above.
It requires the selected Monthly to **already exist**. It does not create a
missing note, substitute today's month or limit charges to billing days
already reached. The latest JST date is still used for FX validation.

| Request | Result |
| --- | --- |
| `POST /api/v1/subscriptions/runs` with exactly `{"target_month":"2025-02","request_id":"<32 lowercase hex digits>"}` | `202 accepted` after durable local admission. The queued receipt is **not** proof of posting. Each POST, including a replay, needs a fresh one-use CSRF token and matching Host/Origin. |
| Same ID, month and enrolled scope | `200 replayed` with the existing request's receipt. No new worker, DAV read/write or FX lookup, even if someone subsequently edits the note or adds a definition. |
| Same ID with a different month or rebound source | `409 request_conflict`; no previous source's receipt is disclosed. A distinct ID competing for a busy worker gets `409 jobs_busy`, not another queued operation. |
| `GET /api/v1/subscriptions/requests/<id>` | Read the local receipt without waiting for remote I/O. A missing receipt (`404`) is **not** evidence that no effect occurred. No reconciliation, submission or token issuance on GET/HEAD. |

The manual flag's launch binding is independent of the scheduler. Switching
the enrolled account/Vault or its role mapping is not an implicit re-arm:
start once with manual admission Off, then opt in to the intended configuration.
Manual admission has no URL, credential, FX, qualification or note-path input.

The ID is claimed in the owner's private SQLite DB **before** worker
dispatch. The key is never recycled: at 16,384 retained requests new IDs
are refused rather than evicting protection for an old one. The receipt
records the selected month, routing-scope digest, status, fixed reason and
verified count—not amounts, subscription IDs, note bodies or credentials.
Rearming for another source does not release the old request IDs. Preserve
the owner's database **and** the posting journal on restart; deleting state
or restoring an older backup is outside this guarantee.

The browser retains only the request ID and month in this tab's session
storage **before dispatch**. A second click doesn't submit another POST.
After response loss or reload use **同じIDで結果を照会**. Do not create
another ID to “retry” an unknown effect. If the process dies, unfinished
admissions become `interrupted`; a duplicate or lookup does not run the
writer to discover what happened. The *separate* month/entry journal still
governs any remote reconciliation. Even if another invocation verifies the
entries later, the interrupted request is not relabelled as their creator.

## Reproduce

```sh
pytest -q tests/test_subscription_rules.py tests/test_subscription_plans.py
pytest -q tests/test_subscription_inputs.py tests/test_subscription_evidence.py \
  tests/test_subscription_journal.py tests/test_subscription_dav.py tests/test_subscription_posting.py
pytest -q tests/test_subscription_fx.py tests/test_subscription_sync.py \
  tests/test_subscription_job_runtime.py tests/test_subscription_job_dav.py
pytest -q tests/test_subscription_run_once_http.py tests/test_subscription_request_recovery.py
node --test tests/subscription_run_once.test.cjs
node tools/check_subscription_plans.mjs --fetch
# Or use a checkout of the pinned public source; no network:
node tools/check_subscription_plans.mjs --core-dir /path/to/ObsidianCore
```

The development checker verifies the Git blob IDs and sizes of the [Core sync
script](https://github.com/upiscium/ObsidianCore/blob/b447e0cdedaf44333a2655eff312f4785edd1efa/98-System/01-script/sync_subscriptions.js)
and its two finance helpers, then runs the actual pinned script with synthetic
in-memory files, a fixed date and a fake FX response. It compares **all Monthly
bytes**, added keys, counts and batch refusal, not just a balance. No user
script, real ledger, FX quote, Obsidian process or networked writer is used.
Offline pytest needs neither Node nor the Core repository.

The writer tests use real HTTP over a private Unix socket, disposable notes,
synthetic provider qualification and fixture FX. They include the actual shared
scheduler, both opt-in flags together, and process exit immediately before/after
the append. The manual tests also execute the **served JavaScript** with a
minimal Node DOM against the loopback Dashboard and that DAV fixture: lose
the 202 response, restore the tab, look up the ID, then explicitly resubmit it
from another tab after a hand edit. No second DAV request is made. This is
wire-contract evidence, not an actual Desktop/Android browser acceptance.
The FX transport is tested with synthetic HTTP responses, not the
live market service. No production `QualifiedSubscriptionScope` is issued;
#303's `CURRENT_PROVIDER_PROOF` still has `C=UNKNOWN`. Saved WebUI schedule
settings do not attest Core client cutover or live provider acceptance.
Do not enable a second writer or disable a device Startup path on the strength
of these tests.
