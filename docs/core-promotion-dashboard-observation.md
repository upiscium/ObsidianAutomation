# Core Promotion: scheduler, last managed-path audit, and effects (#317)

The management Status card separates scheduler status, Live audit, and historical
ordered-change results. The unit
registry reports the timer and the **last systemd execution**. An exit code of
zero is not a verified promotion. `GET /api/v1/status` additionally has a
`core_promotion` field for the **last completed managed-path audit**. Neither
the card nor refreshing it fetches Core, contacts Nextcloud, repairs drift,
or changes a service.

With the ordered-status option, the card also reports the last **local
checkpoint/policy admission failure** and **checkpoint history comparison**,
independently of those three observations.

## Where each fact comes from

| Evidence | Can establish | Cannot establish |
| --- | --- | --- |
| `systemctl show` for the fixed units | A scheduled timer, running/finished oneshot or failure | Which Core revision matches the Vault |
| `checkpoint.json` with the fetched HEAD and policy | The ordered promotion cursor | Absence of independent Live edits; when a remote write was verified |
| Admission check against the fetched commit's parents | Whether the saved cursor equaled, preceded, or demonstrably did not belong to the fetched tip's history **at the check** | A remote effect, a current queue or proof the source branch has never moved |
| Ordered plan, transport result and content-addressed promotion receipt | The primary sources for effects on the **planned changes** | A full current Live audit. The Dashboard does **not** read or relabel these files as a blanket success. |
| Conditional PUT refusal and immediate, complete readback | A specific ordered attempt did not reach its desired state for the refused path | Who edited it, absence of effects on earlier paths, or a conflict still present now |
| Completed #125 `audit_live` | How Core-tracked managed paths compared **as individually read**, under a particular commit, policy and target | A tree snapshot; coverage of remote-only files; a new PUT; who wrote a file; ongoing convergence |
| Repair receipt | An explicitly authorized repair attempt and its individual outcomes | Authorization to repeat a repair or roll back changes; this card neither reads nor executes it |

The managed producer runs its existing audit on the unchanged-ordered-HEAD
path. Before recording an observation it checks the canonical plan, target
binding, HEAD, checkpoint and policy, the number of GETs, and complete
representations for successful GETs. An unframed HTTP 200 is not positive
Dashboard evidence; a 404 is an observed non-match, not authority to create
or delete anything. No additional remote reads or effects are needed by the
handoff. The timestamp is the **start of the reads**, not file mtime or the
time a browser displays a cached result.

If the GET framing is incomplete or the read count does not match the plan,
the managed producer returns `audit_unverified` before storing a drift plan
or refreshing the handoff. The CLI exits nonzero (2), distinct from its
detected-drift exit (3); neither convergence nor a current drift verdict is
claimed.

- `matched_when_read`: the audited scope matched; `up_to_date` is still
  `null`. A GET-only audit cannot itself populate `last_verified_promotion`.
- `live_drift`: at least one path did not match. Only counts, audit time
  and the public Core revision are shown; no path/ETag or body is returned.
- `intentional_drift`: only the exact commit and content-addressed plan in
  the [owner's #317 decision](https://github.com/upiscium/ObsidianAutomation/issues/317#issuecomment-6417151445)
  qualify, not a similar set of filenames. The observed difference remains;
  no repair, publication, or convergence is inferred.
- No accepted record, clock in the future, invalid data, or a read at least
  15 minutes old: no current match/drift verdict. A later systemd failure
  and an earlier completed audit can coexist. A failed/partial audit does
  not refresh the earlier observation.

## Optional handoff (both ends Off by default)

On a separately qualified installation, `--core-audit-status` on the managed
promoter records the last completed audit under its existing promotion lock.
Only the fixed `/var/lib/obsidian-core-promotion-status/last-managed-audit.json`
is replaced, via a new 0600/0640 regular file, `fsync` and atomic rename.
An identical record is a no-op. An older timestamp or invalid prior record
is not silently overwritten. A delivery error (including `fsync` after
rename) is not proof the new file is absent; never retry promotion or
trigger repair on that basis.
`audit_delivery` distinguishes recorded, not requested, unavailable and
unverified. This file is a **last observation**, not an attempt history.
With the ordered-history opt-in, scoped audits use version 2 with an internal
digest of the target binding and policy. Audit-only installations still
write version 1. It remains readable but cannot qualify ordered history.

The same flag on `obsidian-admin-dashboard` enables a fixed-file reader.
The directory must already exist, be owned by the dedicated nonroot
`obsidian-core-promoter`, and not be group/world writable. Its `var` and
`lib` ancestors must be safe root-owned directories. The producer needs to
create files there; the Dashboard needs only directory read/traversal and
read access to the redacted file, not access to the promoter's private
0700 StateDirectory. Reads are bounded to 1 KiB, use directory FDs with
`O_NOFOLLOW`, and reject unexpected owner/mode, links, nonregular or
replaced/changed files. Trust is the provisioned UID and namespace; a
compromised promoter is outside this evidence model. Neither program sets
an ACL or creates the handoff directory. The example units and actual
installation have **not** been changed. A private umask may leave the file
unreadable by the Dashboard; display unknown, do not broaden private access.

```sh
pytest -q tests/test_317_core_audit_status.py tests/test_core_live_reconciliation.py \
  tests/test_admin_dashboard.py tests/test_managed_promotion_entrypoint.py
```

## Historical ordered changes (separate opt-in)

On both the managed producer and the Dashboard, `--core-ordered-status` requires
`--core-audit-status`. Neither flag enables a timer, authorizes a repair or
changes a unit. Only the existing managed producer can deliver a new record.
The reader needs no access to `checkpoint.json`, promotion plans or private
receipts. No private paths, target URLs, ETags, plan/receipt/scope digests or
provider error strings are published in the public JSON.

During an actual ordered promotion under the producer lock, the optional
witness observes the **same** preflight, conditional mutation and final GET
as the managed transport. No extra DAV operation is performed. For each
nonempty planned change it requires a complete 200 representation or the
expected 404, the correct sequence for that path, and the plan/receipt's exact
outcome. Ordinary non-delete file bytes must match their digests. Appearance
updates retain the producer's semantic guarantee for managed keys; this is
**not** equality of the whole private appearance file. The fetched HEAD,
advanced checkpoint, policy, typed receipt and both corresponding fixed
content-addressed artifacts must agree before writing the redacted
`last-ordered-promotion.json` handoff.

| Ordered receipt | What is known |
| --- | --- |
| `applied` | A guarded mutation returned success and its desired state was observed afterward. |
| `recovered` | A guarded mutation was sent; after an ambiguous/non-success response its desired state was observed. This does not identify the writer. |
| `already_applied` | Preflight observed the desired state without sending a mutation for that path. A wholly preexisting nonempty plan yields `verified_noop`. |

An empty plan, an audit alone, or incomplete/unframed GET evidence does not
refresh this handoff. The witness is **not** a new admission gate for the
legacy ordered writer: an ordinary producer `promoted`/advanced checkpoint
may coexist with `ordered_delivery:unverified`. Failure to write the status
file reports `unavailable` without re-executing the promotion (the file may
already have been renamed). `ordered_this_run` in the managed CLI is distinct
from the Dashboard's historical field.

The Dashboard presents `last_verified_promotion` only alongside a later,
fresh audit in the **same observed target and policy**. A v1, stale, future,
older or different-scope audit cannot label a historical success as its own.
This is a historical join of two readings, not a current binding probe or an
atomic Vault snapshot. The historical `head_commit` can be different from a
later audited revision. `live_drift` and a previous verified ordered receipt
can legitimately appear together; `up_to_date` remains null.

```sh
pytest -q -s tests/test_317_ordered_witness.py::test_one_historical_verified_transition_not_a_current_convergence_badge
pytest -q tests/test_317_{core_audit_status,ordered_witness,ordered_status_file,ordered_dashboard}.py
```

The disposable Git/synthetic DAV test observed `GET, PUT, GET` for a verified
update and a lost PUT response, and just `GET` for the preexisting case. After
a subsequent hand edit the audit reported `live_drift`; reading the Dashboard
added zero DAV calls. No production permissions, unit installation or actual
provider canary was exercised.

### Last observed conditional PUT conflict

The same ordered-status opt-in records the most recent qualifying conflict in
`last-ordered-conflict.json`, **separate from the last verified promotion**.
Both ends use the same protected directory and fixed-file rules described
above. The record holds the readback time in UTC, attempted base and head,
a fixed reason, and internal target/policy and plan digests. A repeated read
does not change the time. An identically timestamped but different record
or a malformed prior file is not overwritten.

A record requires all of the following, **during the failed attempt**:

1. The preflight GET established the precondition for that target. The writer
   sent one PUT with that strong `If-Match` tag, or `If-None-Match: *` for a
   planned create; the server returned **412**.
2. The very next operation on the wire was a GET of **that same target**, with
   a complete 200 representation. The transport's comparison failed for that
   change. Ordinary file bytes must differ from both base and desired; for
   Appearance updates the writer compares managed keys, not private JSON
   fields or serialization. A 412 followed by the desired state is
   `recovered`, not an incident. A preflight refusal, connection error, 404
   readback, unframed GET or mismatched receipt text cannot establish it.
3. Under the existing producer lock, the checkpoint is still the original
   base, and the fetched HEAD, active policy, target scope and fixed private
   plan agree with the attempt. The observer neither advances the checkpoint
   nor makes a success receipt. It does not assert that earlier changes in a
   multi-file plan had no effects.

On a transport conflict the managed CLI still exits **3**. In ordered-status
mode, `conflict_delivery=recorded` means this incident was persisted;
`unverified` means the narrow evidence requirements weren't met;
`unavailable` means publication wasn't confirmed. None triggers a retry.

The Dashboard's **最後に観測した反映競合** (`last_promotion_conflict`) lists
the attempted revisions and conflict time. **最後に検証できた反映**
(`last_verified_promotion`) retains its own revisions and verification time.
A fresh v2 audit of the same target and policy is needed to display either.
It can **precede** the incident: a failed promotion does not advance the
cursor or run a new unchanged-HEAD audit. The audit must still be at or
after the historical success to qualify that success. “Matched when read”
is thus compatible with a *later* conflict; `up_to_date` stays null. Neither
row asserts the latest attempt succeeded, that a conflict persists, or that
the Vault has converged.

```sh
# From the #317 worktree. Node runs the served JS against a small synthetic DOM.
pytest -q -s --tb=short tests/test_317_conflict_wire.py
pytest -q --tb=short tests/test_317_*.py
```

With a disposable Git remote and loopback HTTP DAV, the test first promoted
A→B (GET 200, PUT 204, GET 200), then audited B. For B→C it changed the bytes
and ETag after preflight. The measured sequence was **GET 200, guarded PUT
412, GET 200 with the hand edit**: one attempted PUT, no retry. The earlier
success, private receipt, audit and checkpoint were byte-for-byte unchanged.
The served card displayed both time/revision pairs; Dashboard reads made
**zero additional DAV requests**. This tests HTTP conditions and readback,
not production TLS, separate service UIDs/ACLs, or a live Nextcloud instance.

### Separate Linux identities and the private umask (isolated #317 gate)

`tests/test_317_role_boundary.py` runs only in an explicitly enrolled
rootless container. Its `/etc` (including NSS), `/var/lib`, `/work` and
`/tmp` are disposable tmpfs; the image root is read-only and only loopback
is available. No service is installed or run by systemd. It uses the real
fixed paths, producer UID lookup, managed CLI, TLS request adapter and
Dashboard read functions. A read-only Git bundle substitutes for the public
Core repository; all credentials, keys and note bytes are fixture-only.

* **Promoter** (`10021`, fixture `obsidian-core-promoter`): sole unprivileged
  writer of the managed state and the three status records. The fixture
  policy, credential and reviewed bundle are readable, not writable, by
  this UID. Its ordinary conditional update is followed by verified readback.
* **Web** (`10022`, `obsidian-admin-web`): a named `r-x` access ACL on the
  status directory permits traversal/reading, not entry creation or rename.
  By itself it is **not enough**. With `UMask=0077` and no default ACL, the
  three `0600` files remain readable only by the promoter. A named
  **read-only default ACL on this directory alone** applies to its *next*
  temporary inode/atomic replacement, not to existing files. Only after
  replacement can Web read the `0640` slot. The group-class bits are an
  ACL mask: the owning-group and other entries grant no access. The test
  checks each resulting inode and its actual ACL entries.
* **Different job** (`10023`, `obsidian-ai-sync`): no status or private
  state access. Neither this UID nor Web can read the fixture credential,
  open the private lock, plan, receipt or checkpoint, change the slots,
  or publish an observation. Their managed CLI runs send no DAV traffic;
  the synthetic endpoint separately refuses unauthenticated updates.
  The role processes have no supplementary groups or permitted/effective
  capabilities; the namespace supervisor is not the tested writer.

After an A→B success and audit, a manual edit at the server's comparison
point makes B→C fail with `GET 200 → If-Match PUT 412 → GET 200` (the edited
bytes). Two fresh promoter processes, while the edit remains in place,
each send **one preflight GET and no PUT**. Reading the Dashboard adds no
DAV traffic. The earlier success receipt, checkpoint at B, historical
observations and edited representation are retained. This does not add a
permanent ban on a later independently authorized transition or prove that
the remote state cannot change again.

This gate qualifies the **tested ACL profile on tmpfs**, not the identity
mapping, default ACL, service sandbox, credentials, or HTTPS peer of any
installed system. In particular it is not authorization to widen the
private StateDirectory, provision host users, change a timer or enable
either status flag in production.

These are latest-observation slots, not an exhaustive attempt log. Other
incident types and operator/deployment acceptance remain. This work is on a
child of `feature/298-management-dashboard`, not an integration of Draft #311
into `main`.

### Local checkpoint policy mismatch (not HTTP 412)

[#317's acceptance criteria](https://github.com/upiscium/ObsidianAutomation/issues/317)
explicitly say that matching source and checkpoint SHAs must not mean
`up_to_date` when the policy differs. The managed producer already refused
this case; its previous three status records could show the old successful
promotion and audit but **not why the new run stopped**.

The existing `--core-audit-status --core-ordered-status` opt-in now covers
`last-policy-mismatch.json` in the same protected handoff directory. Only
when the already parsed checkpoint's policy SHA-256 and the hash of the
configured policy **bytes** compare unequal does the writer record the stop.
It uses the exact comparison and revision pair inside the original lock,
before consuming a DAV credential or doing Live I/O; the no-change path
also checks again under the audit lock before any GET. Not opening the policy,
a malformed checkpoint, an unsupported version, lock contention, a later
change *during* an audit or an unrelated service error is not proof of
this mismatch. It is not a policy syntax or semantic-difference diagnosis.
The refusal remains exit `2` if the feature is off or the optional delivery
fails. `policy_mismatch_delivery=recorded` or `unavailable` reports only the
handoff, never an effect. The producer does not repair, advance or retry it.

| Dashboard observation | Meaning |
| --- | --- |
| **最後に観測したポリシー不一致** / `last_policy_mismatch` | Last witnessed local refusal, fixed reason `checkpoint_policy_sha256_mismatch`, time of comparison, checkpoint and fetched source revisions (which **may be equal**). `fresh`/`stale` is the age of this observation, not a running/cleared incident or current Live state. |
| **最後に検証できた反映** / `last_verified_promotion` | Previous verified ordered change/no-op, still requiring the same scoped, fresh Live audit. Never minted, re-timed or erased by a policy refusal. |
| **最後に観測した反映競合** / `last_promotion_conflict` | A different failure *after* conditional PUT and readback. Neither of the two failure records supplies or clears the other. |

This new event describes a **local process**, not a remote target/policy
binding. It can be shown without a valid Live audit, but cannot establish
which target is current or whether the old audit covers today's configuration.
At 15 minutes the stop is marked as historical/stale; missing, unreadable,
malformed or future data gives no verified stop. Neither case means healthy.
A subsequent run may legitimately pass the gate; absence of a new failure
is not evidence of recovery. Only the two public Core revisions, a UTC
timestamp and fixed fields leave the process. No policy hash, policy content,
credential or private path is in the new record or public API. The Dashboard
does not open the actual checkpoint, config, Git cache or Vault. No unit,
ACL or default flag has been changed.

Focused regression: `pytest -q tests/test_317_policy_mismatch.py
tests/test_317_policy_status_file.py`. The separately guarded role suite
also exercises the same-SHA case using the real managed CLI, then renders
the served Dashboard JS under Node (simulated DOM) as the separate Web UID.

### Fetched history: pending, stale checkpoint, or unverified

A different SHA is **not** a stale checkpoint. [Acceptance item 3](https://github.com/upiscium/ObsidianAutomation/issues/317)
distinguishes pending/no-change, stale checkpoint and missing or unreadable
evidence. After a successful fetch and checkpoint/policy validation, the
Promoter compares the saved base with the immutable `origin/main` tip under
its existing lock. The Web UID reads only `last-checkpoint-history.json` under
the same opt-in (`--core-audit-status --core-ordered-status`). Neither reading
the new row nor refreshing the card runs Git, opens the private checkpoint,
reads credentials, contacts Live, or starts a repair.

| `last_checkpoint_check.relation` | What the operator can infer |
| --- | --- |
| `same_revision` | Base and source SHA were equal. A separate Live audit, not SHA equality, checks managed bytes. |
| `pending_descendant` | The ordered plan was built for a distinct descendant. Its changes were pending **at admission**, before the credential read or any DAV. It is not a receipt, promise of a write, or statement that the queue is still pending. |
| `base_not_in_fetched_history` | The writer refused. A complete bounded traversal from this tip through **all parents** excluded the base. The run stopped before the first DAV call. This is the *stale checkpoint* case, whether or not another local ref/object still retains the base. |
| `unverified` | The writer could not establish the required ancestry, and the available evidence does not justify “base absent.” Refusal remains refusal; missing or unreadable handoff data separately renders as *未確認*. |

The writer requires both its configured `merge-base --is-ancestor` check
and a check against immutable parent links. The latter ignores replacement
refs, grafts and commit-graph acceleration; it does not override a refusal
from the original writer view. The negative proof is **diagnostic only**
and is not run when history reporting is off. For a failed base lookup it
requires an exact local Git `missing` response (not just an error code);
for a negative ancestry predicate it verifies that the base is a commit.
Neither fact suffices alone. A non-shallow cache and an exhausted, successful
`rev-list` of the pinned tip excluding that base are also required. Local
checks do not fetch missing objects. A shallow boundary, an incomplete walk,
Git/timeout error, or more than 4,096 reachable commits cannot prove
absence. The bound is **not** a length limit on a normal forward promotion.
We trust the dedicated producer, Git and its private object store; this is
not a forensic integrity audit or proof about other refs or a later fetch.

On a history refusal, the managed CLI with ordered status enabled reports
exit `2`, `checkpoint_history=<relation>` and `history_delivery=recorded` or
`unavailable`. Failure to save an optional observation does not advance the
checkpoint, authorize or retry a PUT, or undo a valid forward plan. Failure
before a usable revision pair exists (for example a fetch error), or a
policy refusal, does not mint a new comparison. The last recorded check
keeps its own timestamp. At 15 minutes its **observation age**, not its Git
relation, is `stale`. No receipt, audit, 412 or policy incident is replaced
by this row; `last_verified_promotion` and `up_to_date` retain their earlier
contracts.

Focused controls: `pytest -q tests/test_317_history_cycle.py
tests/test_317_history_qualification.py tests/test_317_checkpoint_status_file.py`.
The separate guarded role fixture compares equal-content independent
histories both with and without the old base object cached. It also holds a
real planned descendant just before its credential read so the separate Web
UID can render the pending comparison **before** Live I/O.
