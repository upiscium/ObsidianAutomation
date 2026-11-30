# #596: Core Startup source profiles and device cutover

**Not a deployment instruction or acceptance certificate.** The [Generate /
Sync source profile](core-manual-run-once.md) now connects the pinned public
Core commands to the existing Run Once jobs. Its Chromium test uses a real
browser and disposable DAV, but simulates the Obsidian host; the settings
tests use a simulated tab. Neither inventories an installed client nor stops
a device writer. Do not enable production generation on this evidence.

## Pinned Startup profiles

`tools/core_run_once_patch.py` prints one complete diff against **public Core
`b447e0cdedaf44333a2655eff312f4785edd1efa`**. Supply `--core-dir` and an
explicit `--feature`; do not stack diffs. All profiles keep the desktop
Startup's CSS/Appearance sync. Mobile runs these modules, in order:

| `--feature` | Mobile Startup after patch | Core manual buttons opening Automation |
| --- | --- | --- |
| `periodic` | CSS, Recurring, Subscription | None (Generate and Sync stay local) |
| `recurring` | CSS, Periodic, Subscription | Generate |
| `subscription` | CSS, Periodic, Recurring | Sync |
| `both` (unchanged meaning) | CSS, Periodic | Generate and Sync |
| `all` | **CSS only** | Generate and Sync |

Here **Periodic** is the automatic Daily/Monthly **pair**, not every caller
that can create a Daily. For `periodic` and `all` the diff removes the
mobile call *and* its fixed loader entry. The public legacy
`99-startup/create_periodic_note.md` path stays present but is inert. Even a
stale wrapper calling the **updated** `01-script/create_periodic_note.js`
gets `ok: false, reason: "periodic_startup_delegated"`, not a write or a
claim that the server ran. Desktop's old Periodic call was already commented
out. The Periodic handoff makes no Startup HTTP request, adds no
`/core/periodic` route and has no automatic fallback. The exported `*_writer_profile` fields in
`templater.startup_configuration` name the intended source owner; the separate
`manual_run_once` mapping covers only the migrated Generate/Sync entries.
Neither sets a server mode or changes a user's Templater registrations.

### Reproduce the isolated source checks

From the #596 worktree, with Node 22 and `OA596_PUBLIC_CORE` set to a
disposable **public source** checkout at that pin (not a Vault):

```sh
pytest -q -s --tb=short tests/test_core_run_once_patch.py
```

The test generates a separate temporary checkout for **each** profile, checks
and applies its diff there, and runs the Core CSS build check, repository
validation, public-interface audit and Node suite. Look for
`core_profile_calls`, `core_startup_effects`, `core_legacy_startup` and
`core_manual_task` in its output. For `all`:

- The registered desktop and mobile templates each ran the real
  `sync_core_style.js`. On first startup only the two managed CSS files and
  `appearance.json` were written under each device's own config directory;
  unrelated Appearance fields/snippets were preserved. Second startup made
  **0 writes**. Both runs made **0 note writes and 0 server requests**. Invoked
  separately, the legacy Periodic wrapper called nothing; the legacy
  Recurring wrapper with its desktop binding called CSS only.
- The **registered QuickAdd `Task: Create`** still runs the original script,
  helpers and templates. With a human-edited Daily, it created **1 Task**,
  modified the Daily once and inserted **1 link under `# Tasks`**. All other
  Daily bytes, including CRLFs and `# Project Progress`, matched. With no
  Daily, it created one from the pinned Daily template, created the Task,
  then inserted its link. **No Monthly** was created or modified in either
  case (the template's Monthly *link* is expected). These tests simulate
  Obsidian's host and local file APIs; they are not multi-device conflict tests.

## Which controls stop which effects?

| Generated effect | Scheduled entry | Other possible entrypoints to account for |
| --- | --- | --- |
| Today's Daily / current Monthly | Periodic saved On **or** `--periodic-notes` | Periodic Run Once; B4's Daily prerequisite and Subscription's current-Monthly prerequisite each run for their own job, independent of Periodic Off. Ordinary manual Task creation can ensure its own Daily and append a link (not a Monthly). |
| Recurring Task create | Recurring saved On **or** `--recurring-tasks` | Recurring Run Once; any device-side Startup, Generate command, or legacy wrapper. |
| Subscription expense append | Subscription saved On **or** `--subscriptions` | Subscription Run Once on an explicitly selected existing Monthly; any device-side Startup, Sync command or legacy wrapper. |

Saved Off applies to **one hook** and does not revoke provider qualifications,
undo a write, retire a device, or disable an independently opted-in manual
route. The one-click Periodic preview does not control a saved mode. The B4
section writer and general manual Task/expense entry are separate responsibilities;
do not stop or extend them as a side effect of changing a form.

## Client-side evidence still needed, separately per feature

1. Record the pinned Core source revision and the **installed** Core/config
   revision on each participating Desktop and Android client, including a
   device that is normally offline. If a participating device is unaccounted
   for, retirement is unknown. An up-to-date checkout, synced preference,
   or server schedule view does not prove which hooks/plugins/commands are
   registered on that device.
2. Inventory active Startup templates (including legacy Periodic and
   Recurring), manual Generate/Sync commands, and wrappers that can still
   invoke a local writer. A not-yet-synced device can have both the old
   template **and** the old callable. Keep CSS/Appearance
   startup, definition editors, normal Task creation and ordinary manual
   expense recording separate. Do not remove registry notes or change UIDs.
3. Test the proposed client entry with a disposable account/Vault, first
   Desktop, then Android on the allowed LAN/VPN boundary. Verify **which
   origin** loads the UI and issues the request. A successful same-origin
   browser test is not proof that an Obsidian-origin POST works. Do not
   add permissive CORS, forge Origin, forward a CSRF token through a note
   or store login credentials in synced Core content. Merely opening the
   Dashboard is not a successful job submission.
4. An explicitly requested Run Once has one retained request ID: test
   offline refusal, lost admission response, reopening the client and
   same-ID lookup. Display **not executed / result unknown** as appropriate,
   not a claimed success or a fallback local write. Test the Subscription
   month selector independently of automatic current-month work. An
   `interrupted` receipt, or a lookup without evidence, is not permission
   to submit the same intended effect under a different ID.
5. Only after separately verifying provider capabilities and authorizing a
   change for that feature: first establish that all old writers for it
   are stopped; then admit the new server entry. Verify actual observed
   effects, not just scheduler admission. Keep a device that has not passed
   the check out of the cutover. This repository has no production
   qualification issuer, and the current indexed-read gate `C` is unknown.

## Rollback boundary

Stop new automatic **and** manual admissions for the affected effect,
including relevant prerequisites in the table. A busy refusal while a PUT
is in flight means stop is **not yet confirmed**. Drain the worker; retain
the private request DB, journals and user notes. Reconcile unresolved create
or append intents against their original scope before restoring the old
writer. Only then re-enable one owner. Never erase uncertain receipts, start
both implementations “just in case”, or delete generated files as rollback.

The server-side [Periodic](startup-periodic-notes.md), [Recurring](recurring-task-occurrences.md)
and [Subscription](subscription-posting-plans.md) contracts and reproducible
fixture measurements are documented separately. None of the steps above
has been carried out on a real PC, phone or Vault by this change.
