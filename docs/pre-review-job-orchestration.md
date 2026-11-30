# Durable pre-review job orchestration v0

## Scope

This contract is the durable pre-review control plane for #64. It accepts one
explicit immutable Context and coordinates identity-scoped Generator, Validator,
Reader, and Evaluator workers until the selected generation reaches Human Review.

It never approves, rejects on behalf of a Human, executes, transports, or writes
canonical Vault content.

## Authority boundary

The job database is scheduling/progress metadata only.

```text
05-Context/<sha>.context.json
        |
        | explicit submit
        v
02-Orchestration/
  recipes/<sha>.recipe.json
  pre-review-jobs.sqlite3
```

A job state is never evidence that:

- Validation accepted a proposal;
- Evaluation produced a particular recommendation;
- a Human approved or rejected anything;
- a canonical mutation occurred;
- a Receipt exists.

Those statements remain authoritative only in their existing immutable lifecycle
artifacts.

## Identity model

The logical job identity is deterministic:

```text
job_id = SHA256(
  record_version
  + pipeline
  + exact Context SHA
  + exact Recipe SHA
)
```

Submitting the same Context + Recipe again resolves to the existing job and
does not create another generation.

A Human/operator may explicitly request regeneration. Regeneration creates a new
`generation_id` under the same logical job. Automatic retries do not silently
become new generations.

Within one generation, each worker invocation has a separate deterministic
`attempt_id` based on generation, stage, and attempt ordinal. LLM inference is
therefore not described as exactly-once.

## Recipe

The immutable recipe pins only bounded processing identity:

- Generator implementation revision;
- Generator prompt version/hash;
- Generator provider/model identity and model configuration;
- deterministic Validator policy name;
- Evaluation Context selection policy and `top_k`;
- Evaluator implementation revision;
- Evaluator prompt version/hash;
- Evaluator provider/model identity and model configuration.

Recipe v0 stores the immutable processing contracts. New recipes use the current
Generator prompt identity, while the exact historical Generator v0 and v1
identities are also accepted for readability and audit. Historical Generator
recipes remain bound to their stored version/hash and are blocked by current
runtime preflight before provider contact rather than being silently
reinterpreted as v2.

The currently executable pipeline contracts are:

- Generator prompt `knowledge-note-generator-v2`;
- Generator prompt SHA `f510567bdc4b8e936b1f7ba74f93bfde08bc06e0e3ff555ff48219d0c5f8030b`;
- Generator provider `openai-compatible` or `ollama`;
- Generator adapter `openai-chat-completions-json-schema-v1` or `ollama-chat-structured-v0`;
- Validator policy `knowledge-note-v0`;
- Evaluation Context policy `bm25-topk-recall-v0` with `top_k=5`;
- Evaluator output contract `knowledge-note-evaluator-output-v7`;
- Evaluator prompt `knowledge-note-evaluator-v10`;
- Evaluator prompt SHA `b50b9cdbb1a141da4d3cc61fbc2459a061fce1b8189467c5107864b8aff13ebc`;
- Evaluator provider `openai-compatible` or `ollama`;
- Evaluator adapter `openai-evaluator-chat-completions-json-schema-v5` or `ollama-evaluator-chat-structured-v6`;
- Evaluator strategy `groundedness-quality-epistemic-plus-pairwise-candidates-with-independent-verifier-v3`.

The exact historical Evaluator prompt identities
`knowledge-note-evaluator-v3` /
`bf6265294a4b346f12d1951f594760c80221380ccee9993c6ab866b6b1eca937`,
`knowledge-note-evaluator-v4` /
`9411d74c10cd8c3450be6b79f12c644433862a4b292a26db7444d32606ddea3b`,
and `knowledge-note-evaluator-v5` /
`ca9755c7b448be9bb2a42ab41ba182deb7b45785a4099d6ac85d854131a06291`,
plus `knowledge-note-evaluator-v6` /
`45439ec5f3ae0d9dd31fa5af37c45c572b3e520ac87548f0a739acf1ee5f9041`
and `knowledge-note-evaluator-v7` /
`1e3b5b820b9569dc99230abd3c352e7223c1b84a3b93b66667f4a7fc1da9dbac`,
plus `knowledge-note-evaluator-v8` /
`341d88c600e220361ed766118c3f2e362d8f5489ecc8094c330da60fd3ffa6b1`,
and `knowledge-note-evaluator-v9` /
`fd707fda8186aeb09422bd3f0241b6bc1c136a07e7e1ad3acd0967f29b01e7d1`
remain readable in recipes for audit. Runtime preflight requires the current v10
version/hash pair and blocks historical recipes before provider contact.
Unknown prompt identities and cross-paired version/hash values are rejected;
the same exact-pair rule applies to the Generator's supported v0/v1/v2 prompt
identities. This preserves Generator v0/v1 recipe readability without silently
reinterpreting either historical identity as v2.

The supported provider boundary is either the bounded OpenAI-compatible Chat
Completions API or the native Ollama `/api/chat` adapter. Generator and
Evaluator send their existing role-owned JSON Schema through adapter-owned
structured-output fields; recipe options cannot override protocol fields.
Returned content is still validated locally before durable adoption. Provider
endpoints and credentials remain deployment configuration, never recipe data.

OpenAI-compatible APIs do not standardize an immutable model digest. Recipe v0
therefore makes the weaker provenance explicit:

```text
model_identifier = <requested and returned model identifier>
model_revision = identifier:<model_identifier>
model_config.identity_binding = identifier-only
```

Every response must return the exact pinned model identifier. The
`identifier-only` binding is not represented as an immutable model revision.
A future provider adapter may introduce a stronger binding only when the
provider exposes a verifiable immutable revision.

The recipe deliberately has no field for:

- shell commands;
- executable paths;
- arbitrary environment variables;
- credentials;
- Nextcloud/GitHub tokens;
- provider endpoint URLs;
- arbitrary filesystem paths.

Endpoints and credentials remain deployment configuration owned by the relevant
worker identity. `OPENAI_BASE_URL` is private deployment configuration, and an
optional `OPENAI_API_KEY` is supplied only through the worker environment; neither
is admitted into recipes, status projections, or deployment receipts. A worker
must verify its implementation, prompt, policy, response model identity and model
configuration against the pinned recipe before accepting durable output.

## State machine

One generation follows this pre-review state machine:

```text
queued
  -> generating
       -> validating
            -> building_evaluation_context
                 -> evaluating
                      -> awaiting_human_review
```

Any active processing state may enter `retryable_failure`, `retry_exhausted`,
`blocked`, or `deterministic_reject`.

Transient failures are retried at the **same failed stage**, never by silently
restarting Generator. Each new claim records its effective stage limit
(`--max-attempts`, default 3, range 1–10) alongside its ordinal, in the same
SQLite transaction as admission. The completion transaction writes the failed
attempt, any diagnostic, and the generation's state together. On the final
allowed failure the **generation is immediately `retry_exhausted`**. Its
attempt remains `retryable_failure` (the worker event's `status`); the
worker event's `state` describes the generation. No fourth claim, timer tick
or provider call is required. A successful final attempt still advances.

After a commit, fresh status projections and Management API observations show
exhaustion as critical; a stale projection is not proof of current state.
Before commit, readers cannot see a half-completed attempt. Duplicate or stale
completion is rejected without rewriting history. A newly configured limit
can govern a **new** claim but cannot retroactively grant more attempts to a
generation already exhausted. This only changes settlement of attempts the
scheduler counts today. Provider availability, probes and any exemption from
the semantic retry budget are separate (#195); a diagnostic or reason string
is not evidence of provider recovery and does not grant a budget exemption.

`blocked` represents recipe/runtime/binding drift that requires operator
attention. `deterministic_reject` is reserved for deterministic Validator
rejection. `deterministic_reject`, `retry_exhausted`, `blocked`, and
`awaiting_human_review` stop automatic progress.

Explicit `retry` restores the failed stage. Explicit `regenerate` creates a
new generation under the same job.

Each successful stage stores only a selected bounded SHA binding in the
`stage_outputs` table. Downstream workers consume that selected output and
re-validate the immutable artifact itself; they never scan artifact directories
and guess which output to adopt.

Retryable Evaluator failures keep their stable high-level reason
`evaluator_provider_or_output_error`. Current runtimes may additionally store
one bounded diagnostic row keyed by `attempt_id`:

- `exception_class`: one closed class such as `OllamaProviderError`,
  `OpenAICompatibleProviderError`, `ArtifactLifecycleError`,
  `PreReviewJobError`, or `OSError`;
- `diagnostic_code`: one closed operational category such as
  `provider_transport`, `provider_response_contract`,
  `provider_identity`, `provider_contract`, `artifact_contract`,
  `orchestration_contract`, or `local_io`.

The original exception text is never persisted. In particular, diagnostics do
not contain provider response bodies, prompt/candidate text, endpoint URLs,
credentials, authorization headers, arbitrary filesystem paths, or model
output. The same bounded diagnostic appears in the worker's structured journal
event so live and durable evidence agree.

This metadata never writes a Human Review artifact. Both `proceed` and
`do_not_proceed` Evaluation outcomes terminate orchestration at
`awaiting_human_review`. Recommendation interpretation remains Human-owned.

## CLI

Submit an exact Context and recipe:

```bash
obsidian-pre-review-job submit \
  --ai-root /var/lib/obsidian-ai/state \
  --context-sha256 <exact-context-sha> \
  --recipe-file /path/to/reviewed-recipe.json
```

Submitting the same pair again reports `created=false`.

Explicit regeneration:

```bash
obsidian-pre-review-job regenerate \
  --ai-root /var/lib/obsidian-ai/state \
  --job-id <job-id>
```

Read orchestration status:

```bash
obsidian-pre-review-job status \
  --ai-root /var/lib/obsidian-ai/state \
  --job-id <job-id>
```

Read bounded attempt history, including any persisted retry diagnostic:

```bash
obsidian-pre-review-job attempts \
  --ai-root /var/lib/obsidian-ai/state \
  --job-id <job-id>
```

The attempt-history surface is `orchestration_metadata_only`. It exposes
attempt/generation IDs, stage/index, timestamps, status, stable reason code and
the closed diagnostic pair only; it never exposes semantic content or private
provider configuration.

Explicitly retire one historical runtime-incompatible current generation:

```bash
obsidian-pre-review-job retire-historical-runtime \
  --ai-root /var/lib/obsidian-ai/state \
  --generation-id <exact-generation-id> \
  --deployed-revision <exact-current-runtime-sha>
```

This recovery is operator-only and fail closed. It accepts only Generator or
Evaluator generations whose immutable recipe implementation revision differs
from the supplied current runtime revision. Supported terminal evidence is:

- `blocked` with the matching `*_recipe_runtime_mismatch` reason;
- `retry_exhausted` after the matching `*_provider_or_output_error` reason.

It preserves attempts, selected stage outputs, recipe artifacts and Human-facing
projection evidence. Only the generation state becomes `superseded` and the
existing supersession audit table records
`operator_historical_runtime_retire`. Same-revision generations, non-current
generations, Reader/Validator exhaustion and arbitrary reasons are rejected.

Status output contains only hashes, timestamps, generation count/state and the
literal authority marker `orchestration_metadata_only`. It does not include
Context text, proposal text, credentials, provider endpoints, or Review content.

## Persistence

`pre-review-jobs.sqlite3` uses SQLite transactions, foreign keys and
`synchronous=FULL`. The database file is mode 0660 so the narrow
Generator/Validator/Reader/Evaluator operational ACL can share metadata without
sharing semantic artifact authority.

`attempt_diagnostics` is an additive table rather than a schema-version
reinterpretation. Existing databases remain schema-version 1; an old runtime
ignores the extra table, while a current writer creates it idempotently before
recording a diagnostic. Read-only attempt history also tolerates a database
that has not yet been opened by a current writer and reports `diagnostic=null`
for historical attempts.

`attempt_retry_limits` uses the same additive approach. There is no historical
backfill: if the runtime that admitted an attempt recorded no limit, its
completion stays `retryable_failure`, not a guessed exhaustion based on
today's default. Existing pending failures are not rewritten on startup or by
a status read. For a known pending generation and failed stage, an operator
may inspect the latest ordinal with a **read-only** database connection:

```sql
SELECT g.state, a.attempt_index, a.status
FROM generations g JOIN attempts a USING (generation_id)
WHERE g.generation_id = :generation_id AND a.stage = :failed_stage
ORDER BY a.attempt_index DESC LIMIT 1;
```

Compare that indexed, single-stage result with the worker's known historical
limit, if available; without it, keep the pending-failure warning. On the next
ordinary claim the existing stage-count check reconciles a legacy generation
at/over the active limit **before** admitting another attempt. Do not run a
worker merely to inspect status, or reset an exhausted generation in bulk.

Recipes remain immutable content-addressed JSON files so a job can always prove
which fixed recipe it references even if future deployment defaults change.

## Identity worker chain

The reusable worker entrypoints are:

```text
obsidian-pre-review-generator-worker
obsidian-pre-review-validator-worker
obsidian-pre-review-reader-worker
obsidian-pre-review-evaluator-worker
```

The example systemd chain starts the Evaluator service and pulls dependencies in
this order:

```text
Generator -> Validator -> Reader -> Evaluator
```

Every service runs as its matching existing Linux identity. There is no root
or all-artifact orchestration runner.

A worker invocation processes at most one generation/stage. A service restart
may find a prior `running` attempt left by a crash; it marks that attempt
`interrupted` and settles against its recorded limit. Only an eligible
generation may get a new attempt; recovery never adopts unselected artifacts.

Generator backpressure stops new generation claims when eight current
generations are already `awaiting_human_review`.

## Production rollout

Wave D adds:

- exact-SHA non-editable package deployment;
- production ACL bootstrap for orchestration/read-view/status boundaries;
- a credential-free aggregate status projection;
- a disposable real-provider canary covering duplicate submit, crash/resume,
  provider failure, backpressure, and mirror serialization;
- first-install protection that leaves the pre-review timer disabled until
  manual acceptance passes.

See [Pre-review production rollout and acceptance](pre-review-production.md).

Post-Human-review automatic execution/transport remains intentionally
disconnected from this pipeline.
