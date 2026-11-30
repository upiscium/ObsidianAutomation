# Generate / Sync from Core (#596)

This is a **source integration**, not a change to an installed Vault. It
connects the existing public Core buttons and Templater command paths to the
existing Automation Run Once jobs. There is no new writer, credential, CORS
exception or automatic schedule.

| Pinned Core entry | Browser confirmation page | Existing server opt-in |
| --- | --- | --- |
| Dashboard **Generate recurring**, Task Hub **Generate recurring**, `00-command/generate_recurring_tasks.md` | `/core/recurring` | `--recurring-run-once` |
| Dashboard **Sync**, `00-command/sync_subscriptions.md` | `/core/subscriptions#YYYY-MM` | `--subscription-run-once` |

### Operator-visible behavior

1. The Core command offers a link in a Notice. On first use the operator
   selects the Dashboard origin for this Vault on this device. The launcher
   stores **only** the origin using the Obsidian App instance's
   `loadLocalStorage` / `saveLocalStorage`, not in a synced note. It accepts
   exactly `http://<canonical numeric private IPv4>:<port>` (or `127.0.0.1`),
   matching the current Dashboard bind/Origin contract. No hostnames, proxy
   URLs, usernames, paths or secret parameters. Default port 80 is excluded
   because browsers omit it from the Origin. A private address is **not**
   server authentication or encryption: this path needs a trusted LAN or
   properly restricted VPN. A phone's loopback points to the phone, not to
   the server.
2. Sync suggests the explicit/forced month, active note month, template
   month or local current month. The user confirms or changes it. Only a
   canonical month appears in the link fragment; neither an ID nor a CSRF
   token is passed through Core. Recurring sends no client date: the server
   binds its first admission to a JST day.
3. Clicking the link opens a **top-level Dashboard page** (`noopener
   noreferrer`), not an embedded frame or an Obsidian-origin POST. Navigation,
   reload and ID preparation do not start anything. Only an explicit **Run
   Once** obtains a one-use CSRF token and POSTs to the existing fixed route
   from the Dashboard's own origin. A disabled feature returns 404. Cancelling,
   an invalid pin, not reaching the console or a pre-submit failure cannot
   invoke an old local writer.
4. On a lost response use **同じIDで結果を照会**, including after closing the
   tab and reopening from Core in the **same browser/profile and exact
   origin**. For these two pages, IndexedDB commits one per-feature pending
   ID/target *before* POST. A second open tab must claim that same slot or
   refuse to send; it cannot replace an unresolved request with another ID.
   Reload reads the slot only. A newly suggested month cannot displace the
   pending month. Ordinary Dashboard tabs retain their earlier
   session-storage behavior.
5. The lookup GET reads the server's local receipt. `queued` is admission,
   not a verified effect; `interrupted`, a 404 or a transport error does
   not prove no effect occurred. A new operation requires a separate action
   after a suitable checked receipt. A refused/blocked/evicted browser store
   or a lost device is **not** distributed idempotency: keep the displayed ID,
   do not start a different ID to discover what happened. Where storage is
   unavailable the page can still look up a known ID but must not POST. Do not
   switch origin, clear client state or restore a server backup to “retry”.

### What the Core source profile changes

The developer-only [patch emitter](../tools/core_run_once_patch.py) reads
fixed Git blobs from a **public source checkout at
`b447e0cdedaf44333a2655eff312f4785edd1efa`**. It checks the commit and
blob IDs and emits a reviewable unified diff on stdout. It cannot apply it
or change a device. For the manual handoff choose `recurring`, `subscription`
or `both`. `both` does **not** transfer unattended Periodic Notes; choose
`all` for all three, or `periodic` for just Daily/Monthly Startup. See the
[Startup profile matrix and Task compatibility tests](startup-client-cutover.md#pinned-startup-profiles).

```sh
python tools/core_run_once_patch.py --core-dir "$PUBLIC_CORE" --feature both > core-source.diff
git -C "$PUBLIC_CORE" apply --check < core-source.diff
```

The existing button IDs, wrapper filenames and desktop `tp.user` / mobile
fixed-path loader for each manual command remain unchanged. The selected
Generate/Sync `98-System/01-script` entry becomes the [navigation-only callable](../integrations/core-run-once/launcher.js).
The matching calls and allowlist entries are removed from **public source**
Startup, including the legacy recurring wrapper. CSS, normal Daily/Monthly
openers and manual definition/Task/expense workflows are not transferred.
The generated setup manifest, instructions and tests describe that chosen
profile. The original Generate/Sync writer bytes are retained as **test-only
text oracles** under repository-owned `.github/test-fixtures/`, not as
callable fallbacks in the Vault. The patch does not alter or merge any other
Core branch/PR. An installed machine may still have different scripts or
private startup registrations; use the [per-device evidence and rollback
checklist](startup-client-cutover.md).

### Reproduce the client-path measurement

From the #596 Automation worktree, with a disposable **public Core** checkout
at the pin, Node 22, Playwright for Python (`1.56.0` in CI), and Chromium
with sandbox support:

```sh
export OA596_PUBLIC_CORE="$PUBLIC_CORE" OA596_CHROMIUM=chromium
pytest -q -s --tb=short tests/test_core_run_once_patch.py tests/test_core_manual_browser.py tests/test_core_manual_pages.py
node --test tests/core_launcher.test.cjs tests/core_request_slot.test.cjs
```

On Nix use the dev shell's Node as `PLAYWRIGHT_NODEJS_PATH` if the packaged
Playwright driver requires it. This is an opt-in browser/source check; an
ordinary pytest skip without these inputs isn't browser evidence.

The test resolves `templateFile` from the actual pinned Meta Bind button,
runs its original command template and the patched callable, clicks the
Notice link and uses real browser DOM, Origin, IndexedDB, HTTP and CSRF.
Obsidian, Meta Bind and Templater **host APIs are simulated**; the DAV account
and notes are disposable. The server drops the 202 **without sending any
response bytes**. A competing tab with another prepared ID cannot POST.
After destroying the first tab, the test invokes the Core command again.
Before lookup it deletes the generated Task or edits the Monthly to remove
the posted key, so the absence of a second PUT cannot be explained by simply
finding the generated result still there.

| Entry, tested in desktop and mobile wrapper modes | First run at isolated DAV | Explicit same-ID lookup after tab loss |
| --- | --- | --- |
| Generate (server date 2024-02-29 JST) | 216 PROPFIND, 7 GET, **1 guarded Task PUT** | HTTP 200, original created count 1; **0 additional DAV calls**, deleted Task not recreated |
| Sync (selected Feb 2025, server date Jan 31 JST) | 105 PROPFIND, 5 GET, **1 guarded Monthly PUT** | HTTP 200, original verified count 1; **0 additional DAV calls**, human correction preserved |

Measured with sandboxed Chromium 151 on loopback; no trusted headers were
injected into the browser requests. This is **not** evidence for a real
Obsidian external-link handler on PC/Android, native device storage behavior,
production provider qualification or fleet-wide retirement.
