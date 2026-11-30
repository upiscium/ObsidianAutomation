# Rejected Validation Cleanup — bounded preflight (Issue #309)

**State:** real deletion is not enabled. Phase A is a read-only proof;
the conditional-delete executor below is for a disposable in-memory DAV only.
Parent Dashboard integration branch: `feature/298-management-dashboard`.
The user's accepted product contract is **Review-only Obsidian UI**, with
operational incidents in the Automation management Dashboard.

## Why this is a separate authority

The existing `human_projection_cleanup.py` is a six-stage process bound to a
**Human Review decision** (reject/keep as idea) or an Executor terminal Receipt.
A deterministic Validator rejection has **neither** of those authorities.
Simply widening its allowlist or using the former Acknowledge path would let
one authorization bypass a different gate. #287 (Human Acknowledge) is closed.

The original Validator worker first emits a *private* Validation projection
request and only then commits `deterministic_reject` to the scheduler DB.
The Sync publisher writes human-facing documents and immutable publication
results independently and potentially later. A scheduler status or a
`04-AI/30-Validation` filename alone is **not** permission to delete.

## Phase A implementation

`src/obsidian_automation/validation_rejection_cleanup.py` provides:

- `prepare_rejection_cleanup(ai_root, case_id)`: read-only, fixed-case
  eligibility check; **no** WebDAV, producer invocation, Sync trigger or DELETE.
- It requires a **current** job generation whose DB state is
  `deterministic_reject`, with an authoritative completed Validation attempt
  `deterministic_reject / validation_rejected`, and a selected Generation
  stage output with the exact proposal SHA.
- It independently loads the immutable original `10-Validation` record,
  requires `result=rejected` and no accepted mutation, and reconstructs the
  original Validation Markdown from that record and the bound proposal. The
  original private Validator projection request must match **exactly**.
- Searches only fixed `16-Human-Projection/<role>` request directories, with
  a hard `4096` entry bound (configurable at the call site, max 16384).
  There must be exactly one original request for each of the four stages
  Input/Context/Generation/Validation, in the correct producer roles, with a
  successful matching immutable publication result (`created` or
  `already_matching`). Missing/unpublished/over-bound targets are **Pending**;
  duplicates, mismatched digests, unexpected later stages, mutated source,
  invalid role or state are **Blocked**.
- The resulting versioned, canonically serialized, SHA-bound attestation has
  exactly four fixed `04-AI` paths, the case/generation and job, original
  request and publication result hashes, and original content hashes.
  **No caller-supplied remote path or network URL** is accepted.
- `verify_rejection_cleanup` rebuilds the attestation from current
  authoritative local state. The scheduler is also rechecked after the
  projection scan to catch an in-progress regeneration during preflight.
- `store_rejection_cleanup_attestation` is **opt-in**, guarded by the existing
  canonical I/O lock, writes a private immutable case-named document in the
  Validator request area and is idempotent for unchanged evidence.
  `load_rejection_cleanup_attestation` only reads a stored proof. These are
  the **legacy v1** helpers, not the Observer/Sync handoff below.
  **A stored proof is not a remote deletion request.**
- No source projection, original publication evidence, immutable validation,
  attempt history, canonical Knowledge file or user-authored Review is removed.

This strict first slice intentionally requires **all four** original successful
publication results. Legacy cases that lack a stage, have a pending publication,
have multiple ambiguous originals, or exceed the bounded scan fail closed. This
is not a guarantee that all historical rejects are already eligible.

## Phase B: prohibited from activating until independently accepted

Before an actual Sync-only deletion can be connected, implement and test
**all** of the following separately:

1. Separate versioned *server-originated* immutable cleanup intent/result, with
   configured per-role identities/ACL, no GUI/Review delete capability. Build
   from Phase A evidence; do not trust the document alone.
2. Prove there is **no earlier queued/in-flight publisher or Sync replay** able
   to re-create any target after delete. Use a durable non-resurrection guard
   inspected by the publication path, not simply an in-process lock.
3. Under the same canonical-I/O authority boundary, recheck the scheduler,
   attestation, original immutable source publication results and all four
   targets. For every remotely present file, require exact original
   **byte-for-byte content** plus verified strong ETag; otherwise fail closed.
   Stage ordering should preserve Validation until earlier stages are settled.
4. Execute deletion *only* through Sync's narrowly scoped read+conditional
   delete transport using `If-Match: <strong-etag>`; require ETag-safe WebDAV
   behavior, post-delete verification, explicit HTTP 404/409/412/5xx handling,
   and no unauthorized fallbacks or generic rclone upload/delete semantics.
5. Persist idempotent per-target receipts, handle partial crash and lost
   DELETE responses, safe replay and remote resurrection. If the next read
   differs from expected bytes, **do not delete** it. Unknown/changed status
   becomes an actionable operations Dashboard incident, not silent cleanup.
6. Test fake and disposable authenticated WebDAV servers, adversarial remote
   edits, CAS conflict, symlink/path traversal, role privilege, interrupted
   publication, historical case collisions, malformed receipts and real
   end-to-end Vault projection behavior. Final Security/Correctness
   qualification and explicit human deployment approval are separate.

Never run this Phase A proof to infer that production credentials or live Vault
files may be deleted. The single-LXC ADR remains Proposed; final merge to
`main` is separately controlled by integration Draft PR #311. Likewise
ObsidianCore Review-only PR #221 must not be deployed before the management
Dashboard truly surfaces provider, cleanup, and pipeline incidents.

## Independent review hardening (Phase A revision)

Initial Correctness and Security reviews of commit `2b946a0` returned
**BLOCKED**, identifying an insufficient trust binding for the first three
projection stages and a bounded-scan/unsafe-file-read risk. The amended proof
therefore verifies:

- Input against the **immutable Selection** record, Context source bindings,
  selected policy and the original full producer Markdown. Legacy selections
  are checked against exact Context paths, content SHA and byte size.
- Context against the job's exact Context SHA, original canonical Context
  record (legacy or semantic-objective), its producer format and original
  Markdown. Semantic selection/chunk bindings are also compared to Context.
- Generation against the **selected Generation SHA in SQLite**, the
  corresponding hash-verified Generation record, the selected job Context,
  proposal SHA, semantic objective metadata where applicable, and original
  producer Markdown.
- Validation against its immutable rejected Validation record and proposal as
  before. A request that is correctly signed, published and case-labeled but
  points to another source is **not** an eligible original.
- A complete bounded scan of **all** directory entries (including junk names)
  and all four roles before raising Pending. A missing publication result never
  masks a later conflicting Review projection or duplicate stage.
- A nonblocking, `O_NOFOLLOW` reader using `fstat` on the **opened
  descriptor**, regular-file, one-hardlink and per-artifact byte limits,
  including request and published-result files. A path swapped to a FIFO,
  symlink or oversized file must not stall the canonical I/O lock.

These are local tests and source contracts, not proof of production Linux ACLs.
The existing production roles do not grant one role all Reader/Generator/
Validator/Sync and orchestration-DB read access. An **independently reviewed,
least-privilege evidence observer/producer identity and storage path** are
required before deploying the optional private proof-storing helper. Do not
grant Validator arbitrary cross-role reads or give Sync unbounded scheduler
database rights as a shortcut. A local Semantic Deep Planner → Generator → deterministic Validation rejection fixture now exercises the real source-producing chain with a simulated model transport and synthetic publication receipts. Real Nextcloud publication, mixed-role UID/ACL security, and crash/restart under concurrent writers remain required acceptance tests.

Re-validating a proof at a later effect boundary remains mandatory. It
does not by itself stop another publisher from re-creating a deleted note.
**No remote deletion is implemented by Phase A.**


## Job-bound Selection proof for new submissions

Independent Correctness review of the preceding amendment identified a remaining
Legacy identity ambiguity: two immutable Selection records can contain the same
Context sources but different policies, epochs or cycles. Merely verifying
source-byte equality does not establish which Selection was actually submitted
with the job.

The Reader Planner now records a small canonical, **private immutable**
`<generation>.submitted-selection-binding.json` in its existing
`16-Human-Projection/reader` request directory when projection generation is
enabled. The record binds exact job ID, generation ID, Context SHA,
Selection SHA, and recipe SHA. It is emitted **before** the Input request on
normal Legacy and Semantic Deep submissions, and on recovery of pending
submissions. It is *not* a Review note, a Sync publication request, a remote
delete instruction or a new credential.

Phase A re-reads this binding using the same bounded nofollow reader and
compares every identity with the latest-generation scheduler state and
original Input request. Tests verify that a second valid Selection with
identical Context sources but a different policy/cycle cannot replace the
**submitted** Input. An existing binding cannot be overwritten with a new
value via the immutable-store contract.

**Backward compatibility is intentionally fail-closed.** Historic Legacy
generations without a securely recorded job-to-Selection binding are **Pending**,
not automatically eligible for cleanup. No heuristic reconstruction, overwrite,
or silent backfill is performed. Future historical recovery would need
independent, exact original provenance evidence and a separate accepted
procedure.

The immutable Planner binding is an **application-level** evidence record,
not a cryptographic signature or server-enforced immutability guarantee against
a compromised Reader UID. The new least-privilege evidence observer and
per-role ACL design is tracked in #321; producer/consumer separation and
live security qualification remain necessary before Phase B.

### Local follow-up to `#320@b370e6aa`: interrupted Legacy Planner

The original Legacy journal carries the selected rows, policy, epoch and
cycle as well as the digest. A Context with the right source bytes, a
matching cursor, or an idempotent `submit_job` reply alone does not show
that the named Selection is still present.

On recovery the Planner reconstructs the canonical Legacy Selection with
the original seed rule and the journal's before/after Planner state. It
requires the digest and the **saved Selection file** to match those exact
bytes. It doesn't write a replacement. For an already-submitted journal,
an existing case assignment must match its original job, Context, recipe
and Selection **before** revision supersession or other changes. A missing
assignment can be normal before the initial emit; it is not normal once
the cursor has committed and projections are enabled. Neither a wrong nor
a missing record is repaired in the committed-cursor shortcut.

On refusal, preserve the journal and investigate its private source.
Restoring the original, byte-identical Selection can allow normal replay;
don't generate a new Selection to make a historical case eligible.
This check alone cannot prove which Selection was first submitted for a
Context. The admission rule below also applies when resuming a transaction.

### First Selection is recorded at admission, never reconstructed on retry

For a new projection-enabled Planner submission, the Scheduler inserts
`planner_selection_admissions(generation_id, selection_sha256)` in the same
`BEGIN IMMEDIATE` transaction that creates the job and its first generation.
Same Context and recipe still deduplicate the **job**; they do not identify
its Selection. A duplicate returns the recorded digest for the exact current
generation, or `None`. Only the creation branch inserts a row. Plain
`submit_job`, projection-disabled runs and regeneration do not assign a
Selection. Generation 2 cannot inherit generation 1's row.

| At replay with projections enabled | Behavior |
| --- | --- |
| First digest matches, Reader binding not yet emitted | A crash after SQLite commit can resume the same submission and emit its Reader binding and two requests. No second job. |
| No admission, even with a matching old Reader file | `existing_job_unassigned`; no binding, Input/Context request or cleanup proof is created. |
| First digest is for another Selection | `existing_job_other_selection`; retain the original assignment, projections and results. |

An ordinary skipped candidate advances only the scan cursor. It is journaled
so restart does not rerun a projection, update the last successful submission
time or block scanning unrelated candidates. If that journal no longer names
the current generation or no longer agrees with its admission, recovery
refuses and preserves it for investigation; it does **not** adopt a newer
generation. An already-submitted journal with conflicting/missing original
evidence likewise fails closed; do not manually populate the table.

A revision retry may need to supersede a still-unstarted job. Its replacement
must qualify **before** retiring the old generation. The new job/admission,
the existing supersession audit and the exact old→new generation link now
commit together. Replay can reuse that replacement, not a third candidate
or a historical supersession whose replacement was never recorded.

Phase A reads a SQLite snapshot, checks the first digest, the Reader binding
and all four original publications, then rechecks the scheduler authority.
An old database without the additive table is readable without migration:
missing admission is `Pending` even if the Reader file and all projections
agree on a later choice. Only normal write-side schema initialization can
create empty tables; it does not populate them from files. A true projection
conflict or invalid terminal state remains an error, not an automatic retry.
This trusts the private scheduler and immutable source directories; it does
not authenticate an actor who can rewrite them. No new role, credential,
live deletion, timer, rollback witness or permission for Phase B is implied.

### Observer-to-Sync handoff (v2, local and unwired)

The [proposed #322 authority contract at `884216a4`](https://github.com/upiscium/ObsidianAutomation/blob/884216a4d3a636690ac5d4693db8ccbd7f11b8af/docs/adr/0002-rejection-evidence-observer-authority.md)
does not grant the Observer write access to the canonical lock, SQLite,
any producer directory or the Vault. Its pre-existing read-only lock helper
is used unchanged. The optional v1 store in `16-Human-Projection/validator`
requires a writer-style lock and is **not** moved, used as a fallback, or
silently imported into the new proof area.

`rejection_observer_handoff.store_observer_preflight` takes a configured AI
root and independently supplied `job_id`, `generation_id`, Observer UID and
Sync UID. The Observer reconstructs the current proof, even on replay. The
flat canonical `observer_rejection_preflight` v2 record binds those IDs, the
first Selection, Context, recipe, Generation artifact, proposal and rejected
Validation SHA-256 digests, and the four ordered original paths and
request/result/content hashes. They come from **one** Phase A check and its
closing scheduler recheck. No raw note, model text, DB query result or password
is handed to Sync.

The fixed filename is
`18-Rejection-Preflight/observer/<job_id>.<generation_id>.rejection-preflight-v2.json`.
State and stage are preprovisioned, root-owned, and not writable by other
UIDs. The leaf directory is Observer-owned: owner `rwx`, named Sync `r-x`,
group/other `---`, no default ACL. The roles are distinct nonroot identities
without permitted/effective capabilities. Verify the actual named-user ACL,
not just mode bits. Configuration and the ancestry above the state root must
be trusted; neither the two role IDs nor a path is browser input.

Linux publication uses a private anonymous `O_TMPFILE`. Before the name is
visible, the Observer writes the complete bytes, sets and checks an exact
file ACL (owner `r--`, named Sync `r--`, group/other `---`, mask `r--`), then
fsyncs the inode. Linking the fd into the pinned directory cannot replace an
existing name. The Observer checks the visible bytes and fsyncs the directory
before reporting success. Pre-link process exit leaves no named temp;
post-link replay checks and re-fsyncs the same inode. On unsupported tmpfile,
link, ACL or fsync semantics, or a conflicting/damaged entry, **stop**; never
fall back to chmod'ing an old receipt, overwriting it, or using the Validator
directory. These process-exit tests do not establish power-loss behavior.

`read_observer_preflight` is a **read of historical evidence** by Sync. It
requires an independently expected job, generation **and** content SHA-256;
there is no “latest”, alternate generation, directory scan or fallback to v1.
It validates file custody and canonical bytes without opening SQLite, the
original artifacts, a lock or any remote connection. Even the correct hash
of a valid old proof cannot make it a proof for the successor generation.
Reading the *old* expected address still does not show the rejection is
current. The test supervisor passes the expected digest; a trusted production
route for those expectations is not installed. An Observer trusted to write
this directory is not constrained by an OS append-only flag or a signature.

See `tests/test_321_observer_record.py` and `tests/test_321_handoff_uids.py`.
The latter is deliberately skipped unless its test supervisor is explicitly
enabled **inside** a rootless UID-mapped, offline, read-only-rootfs container
with private `/tmp` and `/work` tmpfs. Only that fixture provisions ACLs;
the application does not create users, provision directories or widen any
existing ACL. There is no service unit, Dashboard writer, provider access,
Sync delete intent or permission to delete.

### Sync pre-delete recheck (synthetic WebDAV; GET only)

`rejection_sync_predelete` checks the four *original* Input, Context,
Generation and Validation notes. It cannot delete them. It does not call the
six-stage Human Review cleanup, read database files as Sync, or reuse a
stored Observer proof as evidence of the current generation.

1. **At handoff:** `observe_at_handoff` reads the v2 file for the independently
   enrolled job, generation and proof SHA. Sync asks the distinct Observer for
   a fresh check of that exact proof. Sync opens the four exact requests and
   publication results already needed by the Sync role (no raw producer
   state), checks the frozen hashes and compares the complete remote bytes
   with the original UTF-8 bytes. Only a single strong ETag on an exact
   match is saved. Another fresh Observer check closes this capture.
2. **Immediately before a hypothetical effect:** `recheck_before_delete`
   requires that same in-memory four-tag observation and fixture endpoint.
   It rereads the exact handoff and private publication records and obtains a
   fresh current-generation verdict. It then GETs **all four** in order with
   the respective saved `If-Match`. Even on HTTP 200 the response must be
   complete, carry the same strong ETag and match the original bytes. Only
   after another new Observer check may it return `matched_read_only`
   (`delete_authorized=False`). A refusal returns no successful partial plan;
   a 404, lost response or 412 is not absence-as-success. No rebaseline on
   retry, mutation method, delete intent, tombstone or service wiring.

The existing v1 publication receipts and v2 preflight **do not contain
publication-time ETags**. The tags describe fresh observations at capture,
not the time the notes were created. An edit plus byte-for-byte restoration
*before* capture cannot be inferred; between the two observations a changed
strong tag prevents even restored bytes from matching. A lost in-memory
observation cannot be silently reconstructed as the same check.

For the synthetic fixture the processes use an already connected local Linux
`SOCK_SEQPACKET` channel. Each of the four exchanges pins the peer role by
`SO_PEERCRED` and uses a new 32-byte challenge bound to its phase, IDs and
proof digest. The Observer takes the existing read-only canonical lock and
rebuilds the proof against current scheduler/producer records for **each**
answer; no provider credential or remote body crosses the channel. The
fixture supervisor enrolls both peers and passes the exact expected key.
The application adds neither a listener nor credential/ACL provisioning.
Socket operation timeouts do not impose a total bound on local lock wait.

The only DAV adapter is a GET-only connection to `127.0.0.1` at the
explicit synthetic fixture port. It has no external origin setting, proxy,
credential loader, redirect or retry. Success requires one bounded, exact
Content-Length, no transfer/range or ambiguous coding, and a single strong
tag. Sequential observations are **not** an atomic four-note snapshot or a
generation lease: a note may change after its own final GET, or a new
generation may start after the last authority read. A future effect still
requires effect-boundary revalidation, per-target conditional operations,
durable publication suppression, receipts, independent review and separate
authorization. The following local change supplies the publication guard,
not the effect itself.

### Durable replay suppression for one rejected generation

Sync may install `17-Human-Projection-Result/<generation_id>.rejected-publication-fence-v1.json`
using `rejection_publication_fence.install_publication_fence`. The canonical
`no_republish_rejected_generation` record embeds the v2 Observer proof and
its SHA-256. The generation in the file must match its filename. The proof
binds the job and the four original Input, Context, Generation and Validation
paths, request digests, content hashes and publication-result digests. This
record is owned by **Sync**: it neither replaces the Observer's proof nor
claims that a remote file is absent or was deleted.

* **First installation:** Verify Sync's role, the pinned handoff, the exact
  original private requests and their successful publication results. Ask the
  distinct Observer to check currentness using a new `publication_fence`
  challenge. No provider operation or SQLite read by Sync. Persist a private
  anonymous inode, set mode `0400`, fsync the file, link **without replacement**,
  validate the visible record and fsync the result directory before returning
  `fenced`. A pre-link interruption leaves no visible record and does not
  authorize further work. After visibility but before acknowledgement, the
  publisher already refuses replay; an identical installer retry must re-fsync
  the directory before returning `already_fenced`. This historical return
  needs no live Observer and is not a second currentness verdict.
* **Serialization:** `run_projection_sync`, standalone `apply_request` (now
  requiring the configured `ai_root`) and installation share an exclusive
  `flock` on the pre-existing Sync result directory. The publisher takes
  this lock **before** the canonical I/O lock and holds it through transport,
  readback and, in the batch path, receipt storage. The installer drains
  earlier publication and holds the outer lock, but not the canonical lock,
  while the Observer verifies. Installation cannot recall an earlier PUT;
  a later deleter would still have to recheck the remote state.
* **Replay:** Before MKCOL, PUT, or the ordinary receipt skip, look up only
  the addressed generation. With the fence present, a matching request is
  `suppressed` even if its success receipt is missing. A different request
  for the same protected path, or different bytes at the original receipt
  name, are a conflict, not new authority. An unreadable or invalid record
  blocks those four paths. Such work does not create or update a publication
  receipt. The batch reports `suppressed`, `fence_conflicts`, `fence_unverified`
  separately from `processed`/`created`/`already_matching`; on contradiction
  it continues unrelated work but reports `blocked` (CLI exit 2).
  Normal unfenced runs retain their previous summary. No other generation,
  Human Review, Completed, or other stage inherits this marker.

Keep the trusted state root and Sync's result directory on a filesystem
supporting directory flock/fsync, `O_TMPFILE` and no-replace linking from
`/proc/self/fd`. An untrusted writable result namespace is a configuration
error, **not** evidence that no fence exists. Do not discard these records
with ordinary publication receipts. They protect upgraded, cooperating
Automation publishers sharing the same state; they are not monotonic storage
against restore/rollback, an unpatched writer, a compromised Sync, or an
external Nextcloud client. No production service or deletion action installs
them in this slice. See `tests/test_309_publication_fence_wire.py` for real
process restarts with all four receipts withheld and an empty loopback DAV.

### Conditional deletion and recovery (synthetic fixture only)

`rejection_fixture_cleanup` has two library operations, no CLI, network
listener, service/timer, Dashboard action or production DAV configuration.
`prepare_fixture_cleanup` **does not delete**. It verifies Sync's UID, the
separately enrolled Observer proof, the exact durable publication fence,
the first Selection and the four original request/result bindings. It
compares each remote body's full bytes with its original and records its
strong ETag. The first intent is immutable: it includes the job, generation,
proof digest, ordered stage names/paths, tags, and the fixture's ephemeral
port and random instance ID. An existing intent is never repinned by
observing whatever is at a path on restart. No intent is inferred from a
v1 receipt or a `matched_read_only` result.

`run_fixture_cleanup_step` requires that exact intent SHA and sends **at
most one DELETE per invocation**. Every invocation:

1. Pins the generation and takes the outer publication gate, verifies the
   installed fence, and asks the separate Observer for a fresh, phase-bound
   verdict. Only then does Sync take the canonical I/O lock (so it does not
   wait for an Observer which needs the same lock). The fixture pre-enrolls
   a fixed administrator-owned lock for this job ID; Sync holds a shared lock
   through effect and journal commit. A cooperative Scheduler cannot commit
   `regenerate_job` while it is held. An ordinary root without this enrollment
   retains its old scheduler behavior but cannot run this fixture executor.
2. Revalidates the original local evidence and GETs the four targets. An
   already-settled target must still be absent; every remaining present one
   must have the original bytes and pinned tag. An unexplained absence
   before the first attempt is **not success**. Settles Input, Context,
   Generation and finally Validation; a conflict never skips ahead.
3. Performs a last GET for the exact address on a keep-alive connection to
   the enrolled server. After checking its instance header, framing, bytes
   and strong tag, Sync durably records the attempt, then sends just one
   `DELETE If-Match: "<saved-tag>"` **on that same socket**. No reconnect
   for DELETE, unconditional fallback, alternate path, redirect or rebase.
   This adapter is restricted to loopback in an isolated rootless user/network
   namespace. It takes neither a URL nor credentials. A regular host/port
   is not a test fixture merely because it listens on `localhost`.
4. Records the observed response, then requires a **qualified same-instance
   GET 404** to settle. Each attempt, reply, settlement and definitive hold
   is a bounded, Sync-owned, intent-bound no-replace record in the existing
   result directory. File fsync, exact readback and directory fsync precede
   acknowledgement. The publication fence remains permanently in force.

| What survived an interruption | Recovery decision |
| --- | --- |
| Start but no durable reply, disconnected response, DELETE 404 or 5xx | Read again before considering another send. If absent, record `absent_after_uncertain` — **not** confirmation our DELETE caused it. If the exact original and original tag remain, a separate step may retry the same CAS, within the lifetime budget of two attempts per target. |
| 200/204 but verification GET failed | Keep the acknowledgement; no second DELETE. Fresh verified absence can settle `absent_after_ack`. A present representation is a contradiction. |
| 412, 409, 202 or other unqualified status | Preserve the reply and stop. Do not replace the ETag or interpret the response as a removal. |
| Manual edit, changed tag, reappearance, or acknowledgement contradicted by a present file | Preserve the file and the first observed conflict. There is no automatic reset, including after a later apparent restoration. |
| Four per-target absence settlements | A fresh, read-only four-target audit can report `all_absent_observed`, with separate counts for acknowledged and uncertain outcomes. A historical receipt is not a present-state audit. |

The wire fixture removes only keys from an in-memory dictionary. Source
artifacts, the real Vault, Human Review/Completed and other generations
are not delete targets. The publication gate and generation pin coordinate
only upgraded cooperative processes; they are not a transaction across
SQLite, the provider and all four notes. A strong validator must be enforced
by the server. A server which changes bytes without changing its strong
ETag *after* the last GET, or applies an already-sent request after a
disconnect, is outside an exactly-once guarantee. Four sequential absence
observations are not continuous monitoring. Separately qualified production
identity, endpoint/ACL policy, rollout, incident handling and human acceptance
are still required.
