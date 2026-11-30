# Source-only integration of local #253-onwards work

Base: `43e5a2f27be047f4ea749871fa82a5f320733161` (upstream PR #595).
Branch: `task/oa253-local-integration`. No commit, merge, deployment, live
provider enrollment, or production acceptance is implied.

The first import combined the disjoint #319 claim-budget, #472 SQLite
descriptor-lifetime, and #511 B2-bound HTTPS publication implementations.
Forty files were imported byte-for-byte with baseline checks; the original
worktrees and frozen evidence were not changed. #596 and #316 contributed
192 further disjoint paths; overlapping paths are integrated explicitly.

## Integration contracts

- #511 producer origin capture and post-COMMIT ID notification remain
  independent of the three #596 note jobs and the #316 read-only observers.
  Flags remain opt-in; a notification cannot start a publisher.
- #596's scheduler drains before note-job contexts close. B4 publication
  retains the actual-worker fence, note prerequisite, and section-only CAS.
- #316 read-only Dashboard/status/reload performs no new Git, PUT, resend,
  repair or service operation. Explicit existing Run Once controls are
  separate from status observation.
- HTTP `require_complete_get` remains a write-side whole-note precondition;
  `observe_framing` adds passive evidence only. Neither substitutes for
  provider authority.
- P1 keys remain content-addressed and sharable; B2 run identities and
  public workflow execution identities remain distinct. Canonical legacy
  receipt checks do not weaken v2/v3 same-run publication proof.
- #472's process lock covers short Owner SQLite operations, not provider
  requests or the entire Formatter/Broker. It does not enable a writer.

## Verification state

Integration is in progress. Individual source-tree results are not summed
and do not qualify this combined input. Conflict review and fresh isolated
tests of the combined source are required before any integrated claim.
The #253/#254 updater, #309/#321, #317, #337 and #338 local changes are
not yet included. Production cutover and all-93 acceptance remain open.
