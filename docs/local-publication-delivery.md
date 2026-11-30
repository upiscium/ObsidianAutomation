# #511 P2/A — isolated Local Publisher delivery proof

Status: **experimental fixture-only**. There is no CLI, scheduler, deployed
service, production credential integration or HTTPS/GitHub Core write path.
Merged PR #513 supplies only the P1 no-Push preview. #511 remains open.
P2/A never changes the existing Gitea Actions Runner or live Vault.

## Source authority and execution path

local_publication_delivery.read_verified_b2_run opens the B2 SnapshotJob SQLite
state with mode=ro and query_only=ON. The requested 32-hex run ID must be
both the **latest** by the Job's status ordering and the last inserted
admission in that same SQLite read transaction. If a clock rollback makes
those disagree, neither run is admitted. It also checks terminal
saved/no_changes + verify + valid 40-hex Git SHA, finite ordered creation
and completion times, verified Gitea connection_write state, current connection-generation
binding and nextcloud -> gitea settings. Failed or superseded runs are refused.
This is the *local read model*, NOT cryptographic source attestation or a
per-run authenticated Gitea origin proof. Real source connection identity and
credential lifetime binding remain P2/B.

local_publication_delivery.deliver_disposable_fixture requires all of:

- explicit enabled=True and P1 allow_file_fixture=True
- a private 0700 disposable root with a 0600 fixed-content
  .oa511-p2-disposable-fixture marker
- exactly two file:// Git repositories at root/source.git and root/core.git,
  with separate sibling state directories root/b2-state and root/p2-state.
  Nested Git endpoints and state inside another job's tree are rejected

**All HTTPS destinations, including the real public ObsidianCore GitHub
repository, are rejected before Git or state writes.** No credentials or
normal HOME environment are passed. The P1 validator still runs Core-owned
Node code, so this is NOT an OS sandbox and must never be deployed to
process untrusted live source with write credentials.

Under one local delivery.lock, P2/A reads latest B2 evidence and reuses P1
exact-source/core SHA checkout, semantic Core drift protection, allowlist,
Node validation and local candidate. It independently checks candidate
ancestry, cleanliness and source Projection convergence. It **rechecks B2
latest-run and generation verification and policy digest after P1**, before
durable delivery intent and any possible Push. Both source and Core remote
refs are checked again before an effect.

The single Push uses no force flag, no plus refspec, no local pre-push hook:
a fixed candidate SHA -> refs/heads/main in the disposable core.git remote.
Its result is **not** trusted without an independent bare Git clone readback
of the exact new ref, one-parent ancestry and expected tree.

[#316's optional Gitea workflow observation](github-pipeline-status.md)
shares only that readback. This delivery adapter still rejects non-fixture
push destinations; Dashboard refresh never calls it.

The local 0700 per-run state and 0600 fsynced JSON intent/results bind B2 run
ID, generation, private source SHA, Core-before SHA, candidate SHA, policy
digest, pinned publisher revision and P1 run key. No URL, secret or note path
appears in the receipt. A timeout or failed independent readback leaves
status **unknown**. An explicit re-invocation can compare a still-eligible
unresolved intent with the remote, without automatically sending another push.

## Result vocabulary

| Result | Meaning |
| --- | --- |
| published_verified | Independent fetched ref/parent/tree match |
| no_changes_verified | No candidate; refs unchanged; no Push |
| blocked_conflict | Source or target changed before the write gate |
| unknown | Possible effect with no exact readback proof; never auto-resend |
| reconciled_verified | Later independent fetch matched this still-eligible intent's candidate; not proof of which push caused the match |
| already_published_verified | Historical verified receipt, no new Push |
| already_no_changes_verified | Historical no-op receipt, no new Push |

"Previously verified" is *not* an assertion that the ref is still current.

### Which records actually join?

| Record | Keys it contributes | What it cannot identify alone |
| --- | --- | --- |
| B2 `snapshot.sqlite3`, `runs` | `run_id` and its verified private `remote_ref` (source SHA); separate `request_id` and terminal times | Public candidate, public ref outcome, or credential generation at the time of this run |
| P1 `receipts/<run_key>.json` | Input key over version, source SHA, Core-before SHA, policy digest and pinned publisher revision; `candidate_sha` (null for no change) | B2 run ID. Two runs can reuse **the same receipt and candidate**. `runs/<run_key>/intent.json` or a P1 failure alone is not a delivery. |
| P2 `deliveries/<run_id>/intent.json` | B2 ID and *then-current* generation plus all P1 plan fields, `status=started` | Whether there was a send or any remote effect |
| Same directory's `result.json` / optional `reconcile.json` | All fields of that intent; the outcome of that run's comparison | Current ref, execution of another run, or causation. The v1 receipts have no attempt/recovery timestamps. |

Before a new delivery or reuse, P2 recomputes the v1 P1 key and checks its
receipt; it does not search by SHA, filename timestamp or most recent
success. Every available P2 terminal record must exactly match the frozen
intent except for its permitted status. Missing required evidence or
contradictions refuse verification without replacing the evidence. An
interruption can legitimately leave **no result yet**: an explicit call for
a still-admitted intent can record a later exact comparison, never resend.
A reconcile receipt can coexist with an earlier `unknown` (or absent result),
not a conflicting terminal outcome. An older run's files remain available for
historical inspection; `deliver_disposable_fixture` is **not** a historical
lookup API and does not dispatch/reconcile a superseded run.

The private delivery lock serializes fixture deliveries, **not B2 itself**.
The adapter rechecks admission on reuse, after the pre-send ref reads, and
after a later reconciliation readback before recording its match. These
are observations, not a transaction that locks the upstream service and
both Git refs. The checks assume the private, same-user fixture producer;
they are not signed provenance against a party able to replace all records.

## Test evidence and fixture-only scope

Tests use actual disposable bare file:// Git repositories and the real
SnapshotJob state machine producing SQLite records; simulated server races,
lost acknowledgements, unknown outcomes and independent fetches are tested.
All destinations are local fixture Git files. Neither private Gitea nor
GitHub ObsidianCore is written. Run in the Nix devShell:

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src pytest -q -p no:cacheprovider \
      tests/test_local_publication_delivery.py \
      tests/test_local_publication_preview.py \
      tests/test_public_publish.py tests/test_public_export.py \
      tests/test_snapshot_adapter.py

For the two-run comparison and receipt-join regressions:

    PYTHONPATH="$PWD/src" python -m pytest -q -s --tb=short tests/test_316_b2_*.py

## Production boundaries NOT solved here

1. B2's current SQLite row does not authenticate the private Gitea
   repository used on each historical run, nor bind a signed per-run
   credential generation. P1 cannot currently fetch credentialed private
   HTTPS Gitea. Production requires a pinned read-only connection with
   transport identity and a durable per-run producer proof.
2. Node validator code executes Core-owned scripts, and scrubbed environment
   alone is NOT an OS sandbox. Future Core write credentials must never be
   accessible to the Node validator.
3. This adapter has no HTTPS destination Push or real GitHub scoped deploy
   credential. Do not install or enable it as a live publishing job.
4. A non-force Git Push blocks non-fast-forward overwrites, but is not a
   universal atomic expected-old-ref CAS (e.g. remote rewinds). Production
   needs branch protection/server-side policy and bounded explicit
   reconciliation for ambiguous outcomes.
5. Production WebUI/status, credential lifecycle, rollback and first live
   canary remain separate owner-approved P2/B and P3 tasks. Existing Runner
   must not be automatically deregistered or stopped. B2 WebDAV and
   managed-delete limitations remain upstream.

**Approval boundary:** Source-only P2/A implementation and disposable tests
do not authorize Commit/Push/PR, Merge, production deployment, live Core Push,
Vault writes, new LXC or the existing Runner shutdown.
