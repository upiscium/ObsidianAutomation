# Daily Transport Result atomic publication and replay contract (#338)

Status: **source-only Draft, not an authorization for Writer/Nextcloud**.

## Failure paths fixed

The legacy Transport Result final path was created with `O_CREAT|O_EXCL`
*before* being written. A crash between these steps could leave a partial
canonical result, fail all later retries, or tempt an unsafe repair. The
existing in-place reader also had no inode/byte cap. The new producer uses
the already merged #293 atomic no-replace CAS helper for newly committed
receipts, staging complete/fsynced data before the final rename and fsyncing
the containing directory. Pre-existing receipts are admitted only as strict,
canonical, bounded (64-KiB), single-link, no-follow regular files. Partial,
corrupt, ambiguous or conflicting published receipts fail closed; no existing
receipt is silently overwritten. An interrupted private staging temp remains
an uncommitted orphan, not a cache hit or automatic repair candidate.

Before any new external CAS attempt, an existing receipt is admitted through
bounded/no-follow schema and exact Projection/date/target verification, and
its parent directory is fsynced under the Writer's canonical I/O lock.
The stored `after_content_sha256` also constrains **both the currently
observed remote full-note bytes and the proposed desired bytes**. On any
replay with an existing receipt, the remote GET must already match the
receipt's exact after-hash; this execution may **never PUT** to repair an
existing receipt. A corrupt, contradictory or stale prior receipt therefore
fails before a new Writer mutation. This intentionally refuses to overwrite
unrelated or Progress-section edits made since the previous completed CAS
effect, even if a prospective PUT would reproduce the original desired bytes.
The existing receipt remains immutable.
Both production `apply_pending` and standalone `apply_main` use this gate;
standalone success metadata also reports the saved immutable receipt's
outcome instead of a later different runtime observation.

The transport stage can crash **after the Writer's external compare-and-swap
effect** or after the receipt but before publishing its date-scoped Stage Ref.
A replay can therefore observe `already_desired` even though the earlier,
immutable receipt says `applied`. Previous code hashed the old receipt but
put the **new** runtime outcome in the Stage Ref, so Live Smoke rejected an
otherwise completed stage.

## First committed receipt is the authority

For each projection SHA, the **first valid published receipt** is immutable.
On a replay, apply_projection must independently reobserve the remote desired
content before receipt admission. Reuse is allowed only if the *current*
observation matches the stored receipt on projection SHA, date, target path,
Evidence SHA, Grounded Summary SHA, projected section SHA and exact
`after_content_sha256`. A historical `before_content_sha256`, `outcome`
or timestamp may differ because the first CAS effect and a later read-only
observation have different chronology. The saved receipt's original outcome
is therefore authoritative for the corresponding date-scoped Stage Ref; its
SHA and outcome always describe **the same immutable metadata object**.

This does not authorize overwriting old published receipts, bypassing remote
ETag CAS, treating corrupt published records as misses, or assuming that
`already_desired` proves a previously attempted Writer succeeded. The
existing external state observation must still be correct and bound to the
same target. The trusted, service-owned Transport directory must exclude
other uncoordinated writers; canonical I/O locks serialize only cooperating
producers and are not a security boundary against a malicious actor with
write access to the receipt parent. This ACL assumption requires independent
production admission. Conflicts remain explicit and fail closed.

## Acceptance boundaries

Synthetic fault tests cover prepublication failure, directory fsync failure,
unsafe/special inodes, corrupted final receipt, same-projection replay
outcome drift, concurrent publication, and the Stage Ref binding. The new
reader cap applies **only** to fixed-schema Transport Result metadata, not
model output, Evidence or user-facing Daily Notes.

This source PR alone is not enough to re-enable Daily:
- Independently review runtime/permission compatibility and the first
  receipt's existing mode/ACL with the writer identity.
- Perform separately authorized, isolated end-to-end interrupted Writer
  CAS/receipt/replay tests before a real date-scoped Writer acceptance.
- Resolve #290 semantic-coverage gates; retain #288 Summary runtime/retry
  guards and the stopped Daily timer.
- No Stage/Activate, live Writer, Vault, Nextcloud CAS, historical ref
  rewrite, or timer enable is approved by this document.

## Local acceptance follow-up to Draft R6 (`77a6cc46`)

This section describes **the local worktree changes**, not what is in the
published PR. The original immutable receipt and Stage Ref formats and their
no-overwrite/fsync protocol are retained. There are two different decisions:
whether a still-pending transport may send a PUT, and whether a published
Stage Ref can be treated as a historical completion.

| State on restart (same projection, result path, private store and account) | Permitted action |
| --- | --- |
| New work, no prior intent or receipt | GET the target. If an update is needed, save a durable intent, then make the existing strong `If-Match` PUT and read back. A no-op needs no PUT intent. |
| Sent **or possibly sent**; only the intent is durable | GET only. If both the full representation and projected desired bytes match the reserved after-hash, record **`already_desired`**. It is not evidence the previous process made the change. Otherwise no receipt/ref and no second PUT. |
| Receipt durable; Stage Ref absent | Validate and reaffirm the receipt first. GET only; exact match permits publication of a ref using the **saved** outcome and SHA, even if the new observation is `already_desired`. A missing note stays pending; drift does not authorize repair. |
| Stage Ref visible, including after a crash before directory fsync | Verify the projection, receipt hash, exact bindings and supported outcome, then re-fsync the directory. No DAV request. If inconsistent, report an error rather than skip or replace it. |

The reservation is one sibling of the existing result, `<result>.intent.json`,
in the **same** Transport directory. It is atomically published using the
same primitive/umask as the result. It records a new attempt ID, projection
SHA, a digest of the exact target URL and account, and before/after full-note
hashes. It contains no credentials, URL, username or note text. The file is
retained, including on an uncertain send or known refusal. It is not a success
receipt. In particular, a process can die after reserving and **before** sending;
the next process still cannot distinguish that case merely from the bytes
being back in their original state. A crash before the receipt from an **old**
Writer without this intent cannot retrospectively be made idempotent.

Both CLI entrypoints use the guard under the existing canonical I/O lock.
The scheduled Writer rechecks the terminal ref under that lock and holds it
through ref publication. A losing concurrent scan does not submit another
PUT, perform a redundant GET, or report a second completion. For validated
skips the Writer reads only its permitted Schedule, Projection and Transport
stages, **not** Evidence or Summary. Live Smoke additionally verifies
those upstream artifacts: `complete:true` is local historical evidence,
not proof of the current contents of a remote note.

A bounded successful Daily GET must supply a complete identity representation
with an unambiguous matching `Content-Length` or complete chunked framing.
A matching prefix, a range, mixed framing, or a close-delimited response of
unknown completeness is insufficient to create/reuse a success. Failed
observations are not permission to send again. The strict framing option
does not change the HTTP policy for other transports.

**When a date is blocked:** retain its projection, intent (if present),
receipt and ref together. With the Writer quiesced, the operator first
checks the exact date, projection/upstream hashes, saved receipt SHA/outcome,
configured destination/account and a separately authorized read of the
whole current note. A missing note or unavailable read can be observed
again; if the owner independently establishes the intended exact bytes, the
pending result can reconcile by GET without a PUT. If an edit was intended,
the target/binding is uncertain, a required artifact is corrupt or the
unreceipted attempt predates the fence, leave the date blocked for an
explicit recovery decision (restore the authenticated matching state from
backup or plan a separately authorized revision). Do **not** unlink the
intent, point `--result` somewhere else, synthesize a receipt, or edit an
accepted ref to force a retry. There is no automatic resend/repair command.
Backups/cutover must preserve all these files, not restore a result without
its accompanying state. Legacy v1 receipts remain usable for read-only
reconciliation at the same trusted configuration; they do not identify the
historical server/account by themselves.

Reproduce without any service or provider credentials from this worktree:

```sh
PYTHONPATH="$PWD/src" python -m pytest -q -s --tb=short tests/test_338_transport_restart.py
```

The harness terminates a disposable child at precise boundaries and starts a
fresh interpreter. It exercises real receipt/ref files, the lock, the HTTP
client and the date-scoped Smoke reader; it substitutes upstream evidence,
test-only settings and a loopback DAV server. Process exit and injected
fsync errors are **not** physical power-loss or real Nextcloud/ACL tests.
