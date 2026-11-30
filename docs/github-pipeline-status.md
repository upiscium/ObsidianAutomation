# What the Dashboard has verified about GitHub (#316)

The home page reports the following observations separately. A successful systemd
exit can appear alongside **“GitHub 公開 main の最後の検証済み更新: 未確認”**. This
is intentional: the service is the Compactor, not the public publisher.
Reloading the page reads status; it does not dispatch a job, retry a push,
read the Vault or contact either Git remote.

| Home/API observation (`GET /api/v1/status`) | Primary evidence | Does **not** establish |
| --- | --- | --- |
| `services[id=github-sync].latest_execution` | Existing fixed `systemctl show` observation of `obsidian-github-compactor.service` | A Writer ran, a public ref changed, or a new wall-clock success time |
| `github_pipeline.project_sync.last_pair_completed_at` | If already attached, `B3JournalReadAdapter.detail()` on the single-owner journal: completed Status **and** Overview Writer pair with matching Vault GETs | A new Watcher run, the current Vault contents, public Git, or a causal link to the observed unit |
| `github_pipeline.public_projection.last_ref_check` / `last_verified_ref_match` | The opted-in Gitea publisher's recorded comparison of **one** public `ObsidianCore/main` candidate | That this attempt moved the ref, that CI passed, or that the public ref still points there |
| `public_projection.latest_run_effect` / `last_verified_success` | Whether a particular publisher attempt has a matching accepted fast-forward **and** independent readback, separately from the most recent verified update | A B2→public join or whole-pipeline success. “Latest” here means the attempt **whose read was observed**, not the latest admitted/running job. |
| `github_pipeline.status_requests` | An opted-in legacy Project Status Writer witnessed a failed attempt, another invocation for the **same frozen request**, and its own verified receipt/readback | Full B3 success, a GitHub push, a scheduled future retry, or recovery of a different request |
| `github_pipeline.daily_runs` | Recent **individual B4 run receipts** from the attached `DailyJob` | Recovery of another request for the same JST day, current note contents, or GitHub publication |

`last_attempt` and `last_verified_pipeline_success` for the **whole
pipeline** are `null`; `active_incident` and `retrying` are `unknown`. The
inputs have no shared run identity. A recorded B3 `has_unconfirmed=true`
means the journal contains an unconfirmed attempt, not that an incident is
currently active. The Dashboard neither opens a new journal to fill an empty
field nor substitutes the fresh app's separate, read-only B3 observer job.

## When a public match can be recorded

The [existing workflow](../examples/gitea/public-projection.yml) makes
the same single non-force push when the guarded publisher has produced a
new commit. A local commit or the return value of `git push` cannot advance
`last_verified_success`. If the Gitea variable **`OBSIDIAN_RECORD_PUBLIC_REF`
is exactly `true`** (default off), a separate credential-free check runs
after the push or no-change decision. It only reads the remote: it never
retries the push or replaces its exit code with the result of the check.

A new candidate must be on a clean checkout, have the expected single
parent and projection marker, and change only managed paths. The check
independently fetches `main` into a new bare repository from the fixed
public HTTPS origin, without the SSH push credentials, inherited Git config
or redirects. It compares candidate SHA, parent and tree, then re-reads the
advertised `refs/heads/main`. This uses the [#511 readback](local-publication-delivery.md);
it does **not** enable #511's fixture-only push adapter.

| `last_ref_check.outcome` | Meaning | Advance `last_verified_ref_match`? |
| --- | --- | --- |
| `matched` | The expected candidate matched at readback after the push returned success. | Yes |
| `matched_after_error` | The same independent check matched after a push error. The send's return code remains an error. | Yes (observed match, not a second send) |
| `no_change` | No new candidate and no push; the advertised ref matched the unchanged baseline. | No |
| `ref_mismatch` | The observed ref or candidate comparison did not match. | No |
| `unavailable` | The independent comparison could not be completed. This is **not** evidence the write failed. | No |

An invalid local candidate or inability to record a check creates no new
evidence. A previous match remains explicitly historical after a later
mismatch, no-op or unavailable result. `observed_at` is UTC at **start of
the ref read**; the B3 timestamp is the paired attempt's **completion**.
Neither is the file mtime or the response's `generated_at`. Each ages
independently (`fresh` through 24 hours, then `stale`). A missing/invalid
source yields no timestamps. If the status request fails the page clears
the old GitHub display; an unrelated AI rendering failure does not erase
a valid GitHub observation.

### When a ref match belongs to this publisher attempt

A and B can independently build **the very same commit**, including its
parent and tree. If A's send was rejected, B advances `main`, and A reads
the ref afterwards, `matched_after_error` is a true observation of the
ref, **not** A's success. A zero-return `git push` that says *up to date*
did not advance the ref either.

Under the existing opt-in, the job captures its **single non-force send**
with [Git `push --porcelain`](https://git-scm.com/docs/git-push#_push_output),
full object IDs and one exact source/destination refspec. The sender binds
the report to the repo ID, workflow run ID, run **attempt**, Core-before
and candidate at dispatch. Its exact bytes travel via stdin from a private
per-job temporary file. In a clean environment the read-only observer
compares that report with its own Actions identity and validated candidate.
Only a zero return, an exact fast-forward acknowledgement for those two
SHAs at the fixed Core SSH destination/ref, **and** the independent
HTTPS readback can produce `verified_advance`. No public marker ref, tag,
run ID in a Git commit, force push, resend or second writer is needed.

| `latest_run_effect` | Interpretation |
| --- | --- |
| `verified_advance` | This publisher attempt's single update was accepted; the expected commit/parent/tree and final ref were subsequently observed. |
| `already_present` | Git acknowledged an up-to-date ref, then the independent check matched. No update by this send. |
| `not_sent` | Same-run no-change decision. No push, whether or not a read was available later. |
| `unconfirmed` / `null` | No qualifying pair, another run's report, failed/ambiguous push, or missing/invalid runner identity. A ref-only match can still be shown as such. |

`last_verified_success` now means **attributed publisher advance**, not
“a matching ref was seen.” Its time is the independent read's start time;
`same_as_latest` is determined from private execution keys, never by
comparing times or commit IDs (`null` if the latest has no known identity).
A's later matching read can update `last_verified_ref_match` while leaving
B's verified timestamp unchanged and labeled `別の実行`. A historical
proof does not resolve another run. The legacy match-only value is
available explicitly as `last_verified_ref_match`.

The key is scoped to the dedicated Gitea instance/job and the public Core
destination, **not** a B2 run ID. The [Gitea Actions definitions](https://docs.gitea.com/next/usage/actions/actions-variables/)
distinguish repository ID, repository-local run ID, and attempt within that
run. We require all three as bounded positive decimals. Missing variables,
legacy attempt `0`, unfamiliar output, abbreviated/extra ref records or a
report over 4 KiB cannot attest an advance. There is no timestamp, PID,
candidate-SHA or default-attempt fallback. A trusted Runner and Git/SSH
configuration are assumed; this is not a server-side, signed reflog.

## Who supplies the evidence?

- The fixed, non-root `gitea-runner` account is the only admitted recorder.
  The file is `/var/lib/obsidian-github-publication-status/last-publication.json`.
  The code creates **neither** its directory nor a grant. The directory must
  be producer-owned under protected root-owned ancestors. A dedicated
  trusted job/UID is an assumption, not cryptographic attestation.
- Version 2 holds the latest check, the last verified **ref match**, and
  the last verified **run update**. Private run keys are not emitted to
  the page. A canonical v1 file stays readable as ref-only evidence; its
  match never acquires a run ID during migration. Only a subsequent
  accepted observation replaces the file with v2. Older software sees v2
  as unknown rather than guessing or rewriting it. There is no startup
  conversion, retroactive success or automatic rollback. This is bounded
  history, not an exhaustive journal of every publisher invocation.
  The reader requires a single-link, producer-owned, mode **0640** regular
  file, at most 4096 bytes, with canonical, typed JSON. Links, partial or
  changed reads, contradictory history and future dates are not trusted.
  The writer serializes replacements with a nonblocking directory lock and
  atomic rename/fsync; it refuses conflicting or out-of-order observations.
- `admin_dashboard` and `snapshot_app` have a **separate** default-off
  `--github-publication-status` flag. Off means **no file read**; on means
  read only this fixed local source. The public response contains times,
  freshness and finite codes, not SHAs, paths, URLs, repository inputs,
  credentials or raw errors. No new HTTP endpoint or operation is added.
- **Not deployed:** the example [runner unit](../examples/gitea-runner/gitea-runner.service)
  has `ProtectSystem=strict` and `ReadWritePaths=/var/lib/gitea-runner`.
  That does not authorize writing the new directory. No unit, ownership,
  ACL, credentials or host-to-host transport was changed. If Runner and
  Dashboard are on different hosts there is no implicit receipt transfer.
  Do not copy JSON into a Dashboard-writable location or grant Dashboard
  access to the Runner's working directory to manufacture a match.

## Can a public match be attributed to a B2 snapshot?

**Only in the #511 file fixture is there an explicit delivery intent keyed
by B2 run ID.** Its [record-by-record join](local-publication-delivery.md#which-records-actually-join)
distinguishes two B2 runs even if both observed the same private SHA and
prepared the same public commit. A positive result for B changes neither
A's intent nor its `unknown` result. A later independent comparison might
confirm that the candidate is present; that is not evidence that A sent it.

The shipped [B2 adapter](../src/obsidian_automation/snapshot_adapter.py)
uses the `run_id` in its local work directory, not in the private snapshot
commit. A `no_changes` run verifies the existing private SHA without a push.
The [Gitea example](../examples/gitea/public-projection.yml) runs on a push
to private `main`, not a B2 admission. Its Actions run ID is not the B2
ID. The projection marker in the generated Core commit is not a private
source SHA or run ID. Even a v2 `verified_advance` identifies the public
publisher only, **not** a B2 ID, private source SHA or P1 key.
Even `matched` at this exact candidate therefore leaves the operational
B2→public run association **unknown**. The Dashboard does not look in the
fixture directories, fetch Git or call reconciliation to fill that gap.

## Other evidence in the repository

- #501/#505 read fixed **old-host** Status/Overview producer receipts and
  Status terminal rejections. In particular the existing [terminal model](../src/obsidian_automation/github_pipeline_status_history.py)
  distinguishes a reported ETag 412 and a reported 401/403 from a verified
  `applied`, `recovered` or `already_desired`. An ambiguous 5xx is not an
  authority rejection; a newer success on another proposal doesn't resolve
  the earlier rejection. These records do not prove a new-LXC connection or
  current remote state; this Dashboard does not scan those stores.
- #507/#508/#510/#512 supply B3 journal, bound proposal, readback and Job
  proof. The Writer and its two verification reads are reused, not rerun
  by observation. Existing B4 preview/conditional [Daily publication](github-daily-b4-deterministic-writer.md)
  is GitHub **into the Vault**, not public Git publication. B2 verifies a
  **private Gitea** snapshot, also not public Git.
- Complete attempt sequences, first/latest incident occurrence, HTTP
  401/403 or CAS 412 causes, retry state and recovery for an entire pipeline
  cannot be inferred from two public-ref slots. These #316 criteria, a
  CI run on the proposed revision, and live provisioning remain separate.
  Nothing changes #294 Stage/Activate or authorizes a production canary.

## Same-request incidents: Project Status Writer (Vault side)

The legacy [Project Status queue and Writer](github-project-local-writer.md)
already have a retry boundary. A transient failure can leave the immutable
`<proposal-sha256>.github-status.json` pending. A later worker invocation
can try **those same bytes** again. A terminal result or rejection instead
makes a later scan skip that request. No scheduler, retry command, exception
policy or send path was added. In particular the separate single-LXC B3
journal's `effect_unknown` hold must **not** be cleared to permit this.

`--record-request-incidents` on the existing `obsidian-github-project-status-worker`
opts into passive observation under the Writer's existing canonical I/O lock,
only for its fixed state/request/result layout and exact canonical request bytes.
`--github-status-request-history` is a separate, default-off **read** option
on both Dashboard entrypoints. Neither implies `--github-publication-status`.

- **What is the same request?** A private length-prefixed digest binds the
  canonical proposal SHA, built destination URL and account. A new invocation
  has a distinct private attempt ID and start time. A target match or an
  unrelated receipt with the same project name is insufficient. Redirecting
  the same proposal to a different URL or account doesn't inherit recovery.
  This assumes the trusted service account and configured endpoint retain
  their identities; it does not authenticate a new host or a replaced Vault.
- **What counts as recovery?** Only a later started attempt for the same
  request with this sequence: complete source GET and its single strong ETag,
  conditional PUT of the proposed bytes, complete fresh GET of those exact
  bytes. The returned **and persisted** canonical result must match that
  proposal, target, before/after hashes, outcome and attempt time. An
  ambiguous PUT followed by an exact readback may verify the intended
  state; it does not prove who wrote it. Missing, contradictory, truncated,
  content-range or unqualified framing does not verify a representation.
- **What the page shows.** A later failure advances `last_failed_at` but
  preserves `first_failed_at`. A new same-key invocation exposes its observed
  `last_retry_started_at` (this is **not** a liveness probe). An unrelated
  verified success updates only the separate historical write time. A
  matching verified retry moves that episode from `unresolved` to `recovered`
  with its `recovered_at`; both failure times remain. All times are UTC from
  the producer, not status-file mtime or page load. An already-desired GET
  (no PUT), a cached result, explicit 412/401/403, or a failed/incomplete
  verification cannot mint a recovery. The Writer's normal terminal refusals
  still do not retry. Fixed reasons do not contain provider response text.
- **Retention and authority.** One canonical 0640, single-link, at-most-32-KiB
  `status-request-incidents.json` is updated atomically in the provisioned
  writer-owned, setgid `27-Transport` directory. Only the fixed nonroot
  `obsidian-github-writer` UID can record. The Dashboard reads only this one
  fixed file for this view, not the queue, Writer credentials or per-run
  artifacts. It gets no request keys, attempt IDs, hashes, paths, note text
  or raw errors. The status file keeps up to **32 episodes** and does not
  evict an unresolved case or a recovery to fit another. Overflow or an
  observed start without a paired terminal before the next start flags
  `partial`; even `recorded_only` describes only observed events, not all
  historical jobs. A file/permission/telemetry error cannot cause another
  provider call or turn an older observation into a new success.
- **No live qualification.** This is same-host, dedicated-UID evidence for
  the old Project Status Writer, not evidence that it runs beside the new
  Dashboard. No group membership, ACL, unit, file transfer, or production
  writer was changed. Do not grant broad access to `27-Transport` to fill a
  missing field. New-host and cross-pipeline correlation are separate work.

## B4 Daily: same date, different runs

B4 already allocates a server-side `run_id` for each newly admitted request.
Repeating a `request_id` returns the **same** receipt; it does not re-run the
Writer. A JST date identifies the Daily note, **not the request**. Two
requests can even use the same Standard capture and digest. The home panel
therefore lists separate runs, never a single success or failure per date.

The attached `DailyJob` reads up to 17 rows from its existing SQLite
connection in admission order (`rowid` descending). The history shows at most
16, with `coverage=truncated` if there are more. Dropping out of the display
does not resolve a failure or delete its receipt. Empty history is `[]`;
an unattached, busy, unreadable or invalid source gives `runs=null`, not
“no failures.” A short concurrent settings read may finish first; the
reader waits at most 200 ms for the Job mutex. It does not open a database,
read CAS, call a provider, change schema or request another run.

Each row exposes only the server-issued run ID, recorded JST date (if known),
status, UTC admission/completion times, and publication outcome. In particular:

- `preview_ready` is not a canonical write. `publish_failed` means B4
  obtained a preview but did not confirm publication. It does not establish
  an HTTP cause or that the remote stayed unchanged.
- `published / recovered` means **this invocation's** PUT was ambiguous and
  its readback matched. It cannot clear another run's `publish_failed`.
  `already_desired` means the initial GET matched and no PUT was needed.
- These are the existing trusted Job's **historical** results. The actual
  [B4 publisher](github-daily-b4-deterministic-writer.md) re-admits the
  Standard capture and digest for that date, then calls the conditional
  section Writer. The history reader checks the structure and consistency
  of those recorded fields but does not authenticate an old database, add
  new transport guarantees or re-observe the Vault. Private request IDs,
  capture/digest hashes, paths, note text and raw exceptions are not in
  this view. B4 supplies no parent/retry link across these run IDs.

## Reproduce without a Vault or credentials

From the **#316 worktree**, using non-root Python 3.11+, Git and Node:

```sh
PYTHONPATH="$PWD/src" python -m pytest -q -s --tb=short tests/test_316_*.py
```

For the served-home tests use an environment with `playwright==1.56.0` and
set `OA316_CHROMIUM` to an installed sandbox-capable Chromium; without the
flag those browser cases skip. In a Nix environment `PLAYWRIGHT_NODEJS_PATH` may
also need to name the dev shell's Node. The fixture maps the public URL
to a disposable file-only bare repository and injects systemd properties
and B3 DAV responses. It exercises the real publisher, independent Git
readback, history file, HTTP handler, and served HTML/JS, not real GitHub.
The [dispatch test](../tests/test_316_publisher_workflow.py) separately
executes the example's post-validation shell with a probe for the observer,
including push errors before and after the local remote changed.
The [request-recovery wire test](../tests/test_316_request_recovery_wire.py)
runs `run_worker` on two genuine queued proposals for the **same** synthetic
note/repository/account. Only TLS routing and OS service-identity/location
are substituted; the normal HTTP client, conditional Writer and canonical
receipts are used. Its browser checks A's retry while the provider has its
GET in flight, not merely after the final successful write.

The [B4 same-day fixture](../tests/test_316_b4_history_wire.py) uses synthetic
GitHub input, real Standard CAS, guarded HTTP run admission, the normal Daily
Job/section Writer and a loopback DAV server. A receives 412 after a human
edit; B writes, gets 503, then reads back the exact intended note. After a
separate no-op C and a subsequent external edit, replaying A or B across
restart still returns its own run, with no new CAS reads or DAV calls.
To see just the two transport traces (identical vs different source CAS)
and the optional browser result:

```sh
PYTHONPATH="$PWD/src" python -m pytest -q -s --tb=short tests/test_316_b4_history_wire.py
```
