# Which B2 run supplied this public candidate? (#305 / #511)

[#305](https://github.com/upiscium/ObsidianAutomation/issues/305) accepts B2
through **private Gitea**, not through public Core. The [#511 P2/B checkpoint](https://github.com/upiscium/ObsidianAutomation/issues/511#issuecomment-6633837076)
calls for per-run origin evidence in the terminal transaction. This is the
source-side handoff and a disposable Git delivery proof, not P3 cutover.
The existing Gitea Actions job still receives a private branch push, not a
B2 run ID. Neither its run number nor the commit SHA substitutes for that ID.

| Producer → consumer | What is carried and verified |
| --- | --- |
| `SnapshotJob.submit` → guarded B2 runner | A new B2 `run_id`, distinct from the idempotent request ID. Connection configuration and its generation are captured together. |
| `make_snapshot_runner` → B2 completion | **Opt-in only:** authenticated HTTPS repository metadata before the existing adapter, then metadata and the exact `main` branch SHA after `saved/verify` or `no_changes/verify`. Both observations require the pinned repo ID, clone URL digest, private `upiscium/ObsidianVault`, default `main`, and unchanged generation. No redirects. A failed probe gives no origin; the adapter is never retried on its account. |
| `SnapshotJob._execute` → `publisher_origins_v1` | Insert-only evidence keyed by the **same** run ID in the transaction that completes the job. Both the recorded generation and current connection checks must agree. The first no-op on a never-write-verified connection cannot issue evidence. Recovery does not backfill old, failed or interrupted runs. A contradictory/unstorable offered origin is unconfirmed, not a stuck worker or permission to retry. |
| After COMMIT → `receive_run` | The producer keeps its admission lock until the optional local notification returns. It passes **only the run ID**. The recipient independently opens the fixed producer SQLite database read-only, checks pins, generation, terminal row and newest admission, and retains private `b2-handoffs/<run_id>/source.json`. It cannot start P1, fetch, push, or mark a success. Loss is recoverable by explicit receipt of **that ID** if still eligible. No SHA/time search or replay on restart. |
| `prepare_b2_preview` → `candidate.json` | The local Publisher takes that ID and a trusted configured source, requires the matching producer evidence and handoff, runs/reuses P1's guarded exact-source/Core preview, then checks the full P1 tuple and B2 admission again. It records **which plan the run selected**, not which run first built it. It does not push. |
| Disposable v2 delivery → `inspect` | Under the existing delivery lock, recheck source/Core refs and current B2 origin before send. One exact non-force fast-forward acknowledgement from that send **and** an independent commit/parent/tree/final-ref match are necessary. The reader joins source, plan, intent and result by the run ID and every pinned field. A shared SHA, an error followed by a match, `=`/up-to-date, or a later `reconcile.json` cannot attest an update. |

### Interfaces and trust

The fresh `--state` app defaults to **no capture and no handoff**. The
optional capture pins are `--publisher-origin-repository-id` and
`--publisher-origin-endpoint-sha256` (SHA-256 of the exact credential-free
HTTPS clone URL). To deliver the ID after commit, `--publisher-handoff-state`
additionally selects an existing, private **separate** local state directory.
No scheduler settings, connection credentials, startup services, Dashboard
routes or Git refs are added or changed by enabling receipt capture. It
does add bounded repo/branch GETs to eligible B2 executions.

`python -m obsidian_automation.b2_publication --help` describes the local
commands. `check-origin` checks a **current** run. `receive` accepts a
named current run into the local inbox; `bind-plan` selects a previously
validated P1 receipt for the complete `(source, Core before, policy,
publisher revision)` tuple, without running any code from a repository.
Neither command authorizes a send. Repeating an identical binding is
idempotent; a different binding or an unreadable partial one is refused.
`inspect` reads **historical** evidence only and emits one bounded state
(`source_received`, `candidate_bound`, `fixture_verified_update`,
`fixture_verified_no_change`, `https_verified_update`,
`https_verified_no_change`, or `unconfirmed`). Its exit code alone is
not a publication result. No raw IDs, URLs, secrets, SHAs or file lists
are printed. No inspection contacts either provider.

### Authenticated private Git input (`prepare-https`, opt-in, local preview only)

This operation takes the **named B2 run** and its previously received
`source.json`, not a caller-supplied commit or a Git webhook. It accepts
the exact pinned private HTTPS URL (including an explicitly enrolled
port/prefix), a Publisher policy and revision, and a **separate reader**
enrollment. It does not access B2's `connections.json` or use its writer
token for the fetch. The operator supplies an owner-private directory
(`0700`) and its fixed regular, single-link `gitea-read.json` (`0400` or
`0600`), outside both job states and the system runtime mounts. The exact
fields are `version: 1`, `repository_id`, `endpoint_sha256`, `username`,
and `token`. No token belongs in a URL, command argument or environment
variable. The optional `--reader-ca-file` is a trust anchor for the
**private origin only**; TLS and hostname verification cannot be disabled.

1. Check the B2 completion, current connection and latest admission, and
   compare the received source receipt byte-for-byte to the expected fields.
   Using the reader, GET the exact Gitea repository and `branches/main`:
   `id`, private/full name, clone URL, default branch and exact B2 SHA must
   match. The authenticated principal must explicitly have `pull=true`,
   `push=false`, `admin=false`. This is reported permission on **this repo**,
   not a test of writes or proof that the token has no other privileges.
2. Use real Git smart HTTPS `ls-remote` and a single-branch, depth-one
   `fetch` (no tags, submodules or push). A nonpersisting Git credential
   helper answers only for the exact HTTPS host, port and repo path, with
   the same ID, endpoint digest and enrolled file fingerprint. Redirects,
   proxies, ambient credentials and prompting are disabled. Verify the
   **fetched commit itself**, not just the API branch SHA or successful
   HTTP status. Checkout is detached and credential-free with no remote.
3. Recheck the origin and actual tip before the existing P1 publisher
   runs. Both the Core validator and `node --test` run **without the
   reader**: fixed `/usr/bin/setpriv` + `/usr/bin/bwrap`, private user,
   mount, network and PID namespaces, no capabilities/new privileges,
   empty inherited environment and no inherited data fds. Only reviewed
   system runtime directories and the **read-only Core checkout** are
   mounted; there is no source tree, B2 state, reader directory or host
   home. The trusted parent does the local export/commit and retains the
   existing allowlist, drift, ancestry and final convergence checks.
   An unavailable sandbox or a rejected validator/test never falls back
   to running repository code with the parent's access.
4. Verify private identity/ref and B2 admission again before retaining the
   local candidate and associating it with this run. A cached P1 plan needs
   fresh authenticated Git acquisition and an isolated-validation record
   for the same plan; legacy previews cannot supply this record. A mid-run
   refusal may leave a diagnostic intent/failure, **not** a ready P1
   receipt or verified public effect. An actual no-op has no candidate.

For argument names use `python -m obsidian_automation.b2_publication --help`.
`prepare-https` has no public destination argument or send action; Core
baseline reads use the existing separate, anonymous, fixed public endpoint.
The no-reader P1 API remains credential-free; there is **no fallback** to
it if authenticated preview is requested. The supported sandbox target is
nonroot Linux with trusted merged-`/usr` Debian-family tools, Bubblewrap
with unprivileged user namespaces, and a trusted installed Publisher. No
tool is installed, service enabled, or host permission changed by preview.

The private clone URL and numeric ID are pinned together (IDs can repeat
across Gitea instances). An enrolled run cannot be downgraded to v1 delivery
by dropping the pins. Endpoint and connection digests are private
binding data, not authentication tokens. These are observations of a
trusted local producer, not signatures against a compromised same-UID
writer, proof of no intervening ref moves, or a distributed lock between
Gitea, B2 and Core. An old v1 result may describe matching state but
cannot become `fixture_verified_update`. No retroactive migration.

### Explicit public HTTPS delivery (local API, not installed or scheduled)

`publication_https_delivery.deliver_https(HttpsDeliveryConfig(..., enabled=True))`
consumes an **already prepared**, isolated-reader candidate for the exact B2
run. It does not discover a run by SHA, prepare on demand, or run Node. There
is deliberately no send command, Dashboard action, startup service or retry
worker in this increment.

The separately enrolled writer directory must be owned by the nonroot
Publisher user, canonical and `0700`, outside the reader, B2, Publisher and
sandbox runtime trees. Its fixed single-link regular `github-write.json`
(`0400` or `0600`) has exactly `version: 1`, `endpoint:
"https://github.com/upiscium/ObsidianCore.git"`, `ref: "refs/heads/main"`,
`username` and `token`. No real credential is provisioned by this code.
This pins where this application sends; it does **not** prove token scope
or GitHub branch protection. Do not put this enrollment alongside an
unsandboxed legacy validator or untrusted same-UID service.

Under delivery and preview locks, delivery verifies the received origin,
candidate binding, isolated-validation record, policy, projection and source
ref again. Only the exact candidate is imported, without credentials, into
a **fresh bare send store**. The credential helper is enabled only for the
single non-force push in that store—not in the retained checkout, Node,
private-source reads or independent public readback. Its nonpersisting
helper accepts only the fixed HTTPS host/path and exact enrollment
fingerprint. TLS hostname/chain validation is mandatory; redirects, proxies,
ambient config, hooks, follow-tags, submodules and prompts are disabled.

A durable **v3** intent includes the B2 identity, P1 tuple and fixed HTTPS
destination/ref before any send. Success requires both:

1. The same invocation's exact fast-forward porcelain acknowledgment for
   `before..candidate`, not exit zero or `=`/up-to-date.
2. A new anonymous bare clone with the exact `main`, single parent and tree,
   plus a final independent remote-ref observation and B2/enrollment recheck.

Only then is `published_verified` recorded with both evidence labels.
`publication_state` joins the full v3 tuple and reports `https_verified_update`;
file-only v2 results remain separately named. A no-op has no candidate and
can be `https_verified_no_change`, never an update. Ref conflict, rejection,
lost acknowledgment or failed/mismatched readback cannot become success.
Any existing intent consumes this run's attempt. Reinvocation performs no
Git I/O, repair or retry, including if the result is missing or `unknown`.
Historical inspection remains filesystem/SQLite read-only.

### Acceptance limits

`tests/test_511_b2_publication_wire.py` runs the actual B2 adapter, job and
local Publisher against a fake Vault pull, authenticated loopback TLS API
and two disposable Git repositories. Two B2 admissions see the same private
commit and select the same P1 key and public candidate. A's send is refused;
only B actually advances the ref. A's later inspection, even with B's
success file in A's diagnostic copy, cannot acquire B's verified update.

The separate HTTPS source tests exercise authenticated Git pack transfer
and both real Node checks on disposable repositories. They do not
qualify a production Gitea token, CA, target-LXC namespace support or
multi-repository token scope. The local parent, installed code and OS
are trusted; this is not a sandbox for a compromised parent/same-UID service.
Do not enroll reader secrets alongside a legacy **unsandboxed** validator
or another untrusted same-UID service.
The opt-in HTTPS writer is local code undergoing disposable-receiver
acceptance, **not a production enrollment or GitHub push**. Actual provider and
installed artifact verification, deployment of the write-key parent isolation, branch protection,
first live canary and any later retirement of the existing Runner require
separate gates. In particular, a successful private snapshot or a
verified **fixture** update is not proof of actual GitHub publication.
