# #511 P2/A — isolated Local Publisher delivery proof

Status: **public writes are experimental and fixture-only**. The separate
[B2 run handoff](b2-publisher-run-handoff.md) has a local receipt inspection
command; there is no push CLI, publisher scheduler, deployed service or
production credential integration. A separate [opt-in HTTPS delivery API](b2-publisher-run-handoff.md#explicit-public-https-delivery-local-api-not-installed-or-scheduled)
is undergoing disposable-receiver acceptance; it does not change this
file-only adapter's scope or authorize a real GitHub push.
Merged PR #513 supplies only the P1 no-Push preview. #511 remains open.
P2/A never changes the existing Gitea Actions Runner or live Vault.

## Source authority and execution path

local_publication_delivery.read_verified_b2_run opens the B2 SnapshotJob SQLite
state with mode=ro and query_only=ON. The requested 32-hex ID must be both
latest by status ordering and last inserted admission in the same read
transaction; clock rollback cannot readmit an older run. It checks
terminal saved/no_changes + verify + nonzero 40-hex Git SHA, finite ordered
creation/completion times, verified Gitea connection_write state and current connection-generation
binding and nextcloud -> gitea settings. Failed or superseded runs are refused.
This v1 lookup by itself is *not* per-run origin proof. The separate
opt-in producer records authenticated repository identity and exact branch
observations in the B2 completion transaction. A bound v2 delivery requires
that original row and the matching run-addressed handoff; legacy runs cannot
be promoted by looking up their SHAs in the new connection settings.

local_publication_delivery.deliver_disposable_fixture requires all of:

- explicit enabled=True and P1 allow_file_fixture=True
- a private 0700 disposable root with a 0600 fixed-content
  .oa511-p2-disposable-fixture marker
- exactly two file:// Git repositories at root/source.git and root/core.git,
  with separate sibling state directories root/b2-state and root/p2-state.
  Nested Git endpoints and state inside another job's tree are rejected

**For `deliver_disposable_fixture`, all HTTPS destinations, including the real public ObsidianCore GitHub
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
shares only the independent readback function. Its workflow execution ID is
not a B2 run ID. Dashboard refresh cannot invoke either delivery adapter.

The local 0700 per-run state and 0600 fsynced JSON intent/results bind B2 run
ID, generation, private source SHA, Core-before SHA, candidate SHA, policy
digest, pinned publisher revision and P1 run key. No URL, secret or note path
appears in the receipt. A timeout or failed independent readback leaves
status **unknown**. A restart checks the frozen intent and fetches the
remote again, without automatically sending another Push.

## Result vocabulary

| Result | Meaning |
| --- | --- |
| published_verified | v1: independent fetched ref/parent/tree match only; v2 additionally requires the named origin, exact fast-forward response **and** independent readback (`attributed_update=true`) |
| no_changes_verified | No candidate; refs unchanged; no Push |
| blocked_conflict | Source or target changed before the write gate |
| unknown | Possible effect with no exact readback proof; never auto-resend |
| reconciled_verified | v1: a later independent fetch matched the desired state; not proof of which run caused it |
| ref_match_only | A later v2 read matched, but no eligible same-send acknowledgement and readback were retained together; no attributed success or resend |
| already_published_verified | Historical verified receipt, no new Push |
| already_no_changes_verified | Historical no-op receipt, no new Push |

"Previously verified" is *not* an assertion that the ref is still current.
A mismatch of B2 run, source connection generation, policy revision, or
malformed local record fails closed.

Every legacy v1 intent/result must join the exact canonical P1 receipt,
not just share a candidate SHA. Reuse rechecks B2 admission under the
delivery lock; reconciliation checks again after its network read. A
later v1 match describes state, not which send caused it. Bound v2 file
and v3 HTTPS results preserve the stronger same-run update contracts in
the [handoff documentation](b2-publisher-run-handoff.md). None migrates
legacy observations into an attributed update.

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

## Production boundaries NOT solved here

1. The new optional B2 origin row is a trusted *local* producer observation,
   not a signed cross-host attestation. The new [opt-in authenticated P1
   acquisition](b2-publisher-run-handoff.md#authenticated-private-git-input-prepare-https-opt-in-local-preview-only)
   uses a separate reader and requires isolated Node validation. Actual
   provider enrollment and installed runtime verification remain unqualified.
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
