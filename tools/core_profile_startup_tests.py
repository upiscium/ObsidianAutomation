"""Adapt the pinned Core Startup tests to the selected profile without dropping the legacy cases."""


def update_startup_tests(blobs, test_dir, *, periodic_transferred):
    main = test_dir+"recurring-startup-contracts.test.mjs"
    wrapper = test_dir+"templater-wrapper-contracts.test.mjs"
    text = blobs[main]
    text = text.replace("function startupSource(file)", """const delegated = manifest.templater.manual_run_once;
const owners = manifest.templater.startup_configuration;
const periodicLocal = owners.periodic_writer_profile === "mobile";
const taskLocal = owners.recurring_writer_profile === "mobile";
const billingLocal = owners.subscription_writer_profile === "mobile";
const expected = ["CSS", ...(periodicLocal ? ["periodic"] : []), ...(taskLocal ? ["recurring"] : []),
  ...(billingLocal ? ["subscription"] : [])];

function startupSource(file)""")
    text = text.replace('assert.equal(config.subscription_writer_profile, "mobile")',
                        '''assert.deepEqual(delegated, {
    ...(taskLocal ? {} : {recurring:"/core/recurring"}), ...(billingLocal ? {} : {subscription:"/core/subscriptions"})
  })''')
    text = text.replace("templates: [mobile], subscription_writer: true", "templates: [mobile], subscription_writer: billingLocal")
    text = text.replace("config.profiles.mobile.subscription_writer, 1", "config.profiles.mobile.subscription_writer, Number(billingLocal)")
    text = text.replace('["CSS", "periodic", "recurring", "subscription"]', "expected")
    text = text.replace('["CSS", "periodic", "subscription"]', 'expected.filter(k => k !== "recurring")')
    text = text.replace('assert.deepEqual((await invoke(desktop, false)).calls, ["CSS"]);',
                        'const pc = await invoke(desktop, false);\n  assert.deepEqual(pc.calls, ["CSS"]);')
    text = text.replace("  const recurringFailure = await invoke", '''  assert.deepEqual(pc.errors, []);
  assert.deepEqual(phone.errors, []);
  console.info("core_profile_calls " + JSON.stringify({desktop:pc.calls, mobile:phone.calls}));

  const recurringFailure = await invoke''')
    text = text.replace("[...scripts.keys()]", """[...scripts.keys()].filter(p =>
    (periodicLocal || !p.endsWith("create_periodic_note.js")) &&
    (taskLocal || !p.endsWith("generate_recurring_tasks.js")) && (billingLocal || !p.endsWith("sync_subscriptions.js")))""")
    for name in ("recurringFailure", "missing", "invalidExport"):
        for k in ("errors", "notices"):
            text = text.replace(f"assert.match({name}.{k}.join", f"assert[taskLocal ? 'match' : 'doesNotMatch']({name}.{k}.join")
    mark = '  const periodicFailure = await invoke'
    text = text.replace(mark, '''  if (!billingLocal) assert.doesNotMatch(phone.notices.join("\\n"), /サブスク/);
''' + mark)
    text = text.replace("assert.match(periodicFailure.notices.join", "assert[periodicLocal ? 'match' : 'doesNotMatch'](periodicFailure.notices.join")
    start = text.index('  for (const script of [')
    end = text.index('  assert.match(source, /new Function', start)
    text = text[:start]+'''  for (const [script, local] of [["sync_core_style.js", true], ["create_periodic_note.js", periodicLocal],
      ["generate_recurring_tasks.js", taskLocal], ["sync_subscriptions.js", billingLocal]]) {
    assert.equal(source.includes("98-System/01-script/" + script), local, script);
  }
'''+text[end:]
    start = text.index("  assert.ok(source.indexOf('runCoreScript")
    end = text.index("\n});", start)
    text = text[:start]+'''  const roles = [...source.matchAll(/await runCoreScript\\("([^"]+)"/g)].map(m => m[1]);
  assert.deepEqual(roles, ["style", ...expected.slice(1)]);'''+text[end:]
    text = text.replace("assert.ok(recurringCall > styleCall);", 'assert.ok(taskLocal ? recurringCall > styleCall : recurringCall === -1);')
    text = text.replace("?? []).length, 2);", "?? []).length, taskLocal ? 2 : 1);")
    text = text.replace("runs CSS only on desktop, Recurring on mobile", "runs only the selected device-owned Startup roles")
    text = text.replace("loads only four fixed Core paths", "loads only profile-selected fixed Core paths")
    text = text.replace("before Recurring generation", "and respects Recurring ownership")
    # These three old promises were in onboarding instructions that specifically mandated the phone writer.
    text = text.replace("assert.match(readme, /single.writer/i);", 'assert.match(readme, /Inventory every participating device/);')
    text = text.replace("assert.match(readme, /Recurring Task生成/);", 'assert.match(readme, /Task: Create/);')
    text = text.replace("assert.match(readme, /manual fallback/i);", """if (Object.keys(delegated).length) {
    assert.match(readme, /retained request ID/);
    assert.match(readme, /no local write fallback/i);
  } else assert.doesNotMatch(readme, /now opens the enrolled Automation Dashboard/);""")
    if periodic_transferred:
        # These two checks explicitly require a local pair writer. Test the real public entries of
        # the migrated profile instead. For other profiles the original create/preserve test still runs.
        start = text.index('test("periodic note creation keeps legacy')
        end = text.index('test("legacy Recurring startup', start)
        text = text[:start]+'''test("an old Periodic template registration cannot call any writer", async () => {
  await new (Object.getPrototypeOf(async () => {}).constructor)(startupSource(oldPeriodic))();
});

'''+text[end:]
        start = text.index('test("periodic shared user script creates missing notes once')
        end = text.index("\n});\n", start) + len("\n});\n")
        text = text[:start]+'''test("a stale direct caller of the Periodic user function gets not-run, not success", async () => {
  const mod = {exports:{}};
  const calls = [];
  const denied = new Proxy({}, {get(_,key) { calls.push(String(key)); throw Error("unexpected host access"); }});
  new Function("module", "exports", "app", "window", "fetch", read("98-System/01-script/create_periodic_note.js"))(
    mod, mod.exports, denied, denied, () => calls.push("request"));
  const result = await mod.exports(denied);
  assert.deepEqual(calls, []);
  assert.deepEqual(result, {ok:false, reason:"periodic_startup_delegated", createdDaily:false, createdMonthly:false});
});
'''+text[end:]
    w = blobs[wrapper].replace("const wrappers = [", '''const config = JSON.parse(fs.readFileSync(
  path.join(root,"98-System/99-dev/setup/automation-manifest.json"),"utf8"));
const taskDelegated = config.templater.manual_run_once.recurring === "/core/recurring";
const wrappers = [''').replace("pattern: /tp\\.user\\.generate_recurring_tasks\\(tp\\)/",
                               "pattern: taskDelegated ? /tp\\.user\\.sync_core_style\\(tp\\)/ : /tp\\.user\\.generate_recurring_tasks\\(tp\\)/")
    return {main:(blobs[main], text), wrapper:(blobs[wrapper], w)}
