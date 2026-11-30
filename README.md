# ObsidianAutomation

Reusable automation software for maintaining and publishing an Obsidian Vault while keeping private Vault data and production deployment details outside this public repository.

The repository includes deterministic Vault publication/synchronization components and the production AI lifecycle used to generate, validate, review, and conditionally publish Knowledge Notes while preserving explicit authority boundaries.

## Start here

For production deployment and first-host setup, see [Installation](docs/installation.md).

For the Human-facing AI workflow, including `04-AI` projection, Human Review, post-review delivery, and Completed cleanup, see [Getting started](docs/getting-started.md).

The detailed projection contract is documented in [Human-facing AI lifecycle projection](docs/human-ai-projection.md).

## Optional fixed-service operator console (#300)

The independently released #300 operator console supports five fixed systemd
timer/service pairs, with read-only status and explicitly confirmed
Pause/Resume/Run once requests. Operation receipts distinguish systemd Job
admission from service-level GitHub/Gitea/Nextcloud success. This is a
separately reviewed LAN/VPN-only operator feature, not the unfinished
#298/#311 single-LXC setup Wizard, Connections, Vault Gateway, folder mapping,
or Snapshot/Publisher migration. **Only one automation execution LXC per
managed Vault is supported**; multi-instance active control is unsupported.
The privileged Worker is OFF until its installed source, Unix ACLs, shared
updater locks and private ingress pass exact-revision acceptance.

See [the #300 standalone release scope](docs/releases/300-standalone-20261018.md)
and [operator deployment boundary](docs/admin-operator-operational-runbook.md).

The nonroot `obsidian-snapshot-app --state …` has separate, default-Off
**Global System Settings** panels for [Periodic Notes](docs/startup-periodic-notes.md#webui-periodic-run-once-default-off)
(`--periodic-run-once`), [Recurring Tasks](docs/recurring-task-occurrences.md#webui-recurring-run-once-default-off)
(`--recurring-run-once`) and [Subscription Sync](docs/subscription-posting-plans.md#webui-run-once-for-a-selected-month-default-off)
(`--subscription-run-once`). They submit to the existing note jobs, not to
systemd. None of these flags starts a schedule or qualifies a production DAV provider.
For a write-free preview instead of Run Once, use
[`--periodic-dry-run`](docs/startup-periodic-notes.md#webui-explicit-periodic-dry-run-default-off).
It shows the Daily/Monthly proposals without changing a schedule or creating notes.
To configure the **saved** Periodic Notes schedule, use
[`--periodic-schedule-ui`](docs/startup-periodic-notes.md#webui-saved-periodic-schedule-default-off)
instead of `--periodic-notes`. The first setting is Off. A changed Vault cannot
inherit an active setting; the UI flag supplies no production write qualification.
[`--recurring-schedule-ui`](docs/recurring-task-occurrences.md#webui-saved-recurring-schedule-default-off)
does the same for the **separate Recurring Task job**, instead of `--recurring-tasks`.
Its dry-run counts missing and preexisting Tasks; it cannot create or reconcile a Task.
[`--subscription-schedule-ui`](docs/subscription-posting-plans.md#webui-saved-subscription-schedule-default-off)
manages current-month automatic billing instead of `--subscriptions`. Trial
shows the Monthly prerequisite and number of proposed entries, not posted expenses.
All three saved schedules start Off and can share the existing app timer.
The [pinned Core Generate / Sync adapters](docs/core-manual-run-once.md)
use these same manual Jobs from a same-origin confirmation page. They retain
an unknown request ID across tab closure instead of dispatching a new one.
The [Core Startup profiles and cutover checklist](docs/startup-client-cutover.md)
distinguish `--feature both` (Periodic stays local) from `--feature all`
(CSS/Appearance only at Startup; manual Task → Daily linking is unchanged).
Neither profile activates a server job or changes an installed device.

## Trust boundary

This repository may contain reusable automation code, schemas, tests, prompts, and container definitions. It must not contain production credentials, private Vault contents, internal endpoints, runner registration data, or environment-specific secrets.

The Public Exporter is deterministic and does not use an LLM. The private Vault is the source of projection content; public-repository-owned files are preserved separately.

## Nix development environment

On NixOS or another system with flakes enabled, enter the development environment with:

```bash
nix develop
```

With direnv installed, the repository also provides `.envrc`:

```bash
direnv allow
```

The development shell provides Python, pytest, Git, Node.js, `obsidian-public-export`, `obsidian-public-publish`, and `obsidian-vault-snapshot` from the current working tree.

Nix is for development and manual verification only. Production automation is expected to run independently in dedicated Linux containers and does not require Nix.

## Vault Formatter (read-only Phase 1, #470)

The conservative `98-System/` Markdown format planner does not modify the
canonical Vault. It reports safe whitespace-only-line corrections and an
immutable, deterministic change plan. The conditional writer and scheduled
operations are separate, explicitly gated workstreams (#471/#472).

See [Vault Formatter / Phase 1](docs/vault-formatter.md) for setup, usage,
safety restrictions and tests. Source-only #472 adds a separate Off-by-default
Formatter Job and status controls to the existing nonroot app, documented in
[Formatter operations](docs/vault-formatter-operations.md). Ordinary app startup
never injects a Vault Writer: Auto apply requires independent provider/authority
acceptance before future source integration and production activation.

## Public Exporter v0

The exporter treats the destination repository as two trust domains:

- paths matched by `repository_owned` are preserved and never managed by the exporter;
- every other destination file belongs to the generated projection and is removed if it is no longer present in the allowlisted source projection.

Git metadata (`.git` and `.git/**`) is always protected even if it is omitted from the configuration.

The example policy is in `configs/public-export.example.toml`. Optional `exclude` patterns remove operational or private files from the selected source projection even when a broader `include` pattern matches them; an already-exported excluded path is removed from the destination on the next apply.

### Preview a projection

```bash
obsidian-public-export \
  --source /path/to/private-vault \
  --destination /path/to/ObsidianCore \
  --config configs/public-export.example.toml \
  --dry-run
```

The dry run prints `ADD`, `UPDATE`, and `DELETE` operations without changing the destination.

### Apply a projection

After reviewing the dry-run output:

```bash
obsidian-public-export \
  --source /path/to/private-vault \
  --destination /path/to/ObsidianCore \
  --config configs/public-export.example.toml
```

v0 rejects path traversal, symlinks in managed paths, missing required allowlist entries, and collisions with repository-owned paths.

## Public Publisher v0

`obsidian-public-publish` is the transaction helper intended for a trusted Gitea Runner. It requires a clean `ObsidianCore` checkout, applies the projection, runs repository validation/tests, and creates one local commit only after validation succeeds. It intentionally never runs `git push`.

The production design and example Gitea workflow are documented in `docs/gitea-publication.md` and `examples/gitea/public-projection.yml`.

## Live Vault Snapshot v0

`obsidian-vault-snapshot` turns a stable local mirror of the Live Vault into one private Git snapshot commit. The helper itself has no network access and never pushes.

The recommended production topology uses a dedicated unprivileged Linux container. That container pulls the Vault directly from Nextcloud over WebDAV into a local mirror, verifies the pull, runs the snapshot helper, and pushes only the resulting private Gitea commit. The Proxmox host does not need to mount or authenticate to Nextcloud.

The design is documented in `docs/live-vault-snapshot.md`; the example policy is `configs/vault-snapshot.example.toml`.

## Current scope

The repository currently covers:

- deterministic public projection and publication of the managed ObsidianCore surface;
- private Live Vault snapshot support;
- pull-only AI input mirroring;
- automatic Input Planner -> Generator -> Validator -> Reader -> Evaluator processing;
- Human-facing `04-AI/**` lifecycle projection;
- fail-closed Human Review Intake;
- separated Executor -> Sync -> Executor canonical Knowledge creation;
- post-review `60-Execution -> 70-Transport -> 80-Completed` projection;
- terminal Human-facing projection cleanup while retaining `80-Completed`;
- exact-SHA production bootstrap/update and authority verification;
- GitHub Project status synchronization and Core promotion workflows.

Production credentials, private Vault contents, environment-specific endpoints, and deployment secrets remain outside this repository.

For installation and operational acceptance, follow [Installation](docs/installation.md) and [Pre-review production rollout and acceptance](docs/pre-review-production.md).
