(function () {
  "use strict";
  const button = document.getElementById("periodic-preview-run");
  const status = document.getElementById("periodic-preview-status");
  if (!button || !status) return;

  const reasons = new Set(["pair_planned", "jobs_busy", "source_unavailable", "date_changed",
    "inventory_provider_unverified", "pending_create_intent", "monthly_posting_pending",
    "preview_intent_state_unavailable", "preview_inputs_changed", "destination_conflict",
    "role_unavailable", "template_unavailable", "template_revision_mismatch",
    "inventory_unverified", "preview_unavailable"]);
  let busy = false;
  function validHash(value) { return value === null || (typeof value === "string" && /^[0-9a-f]{64}$/.test(value)); }
  function validPlan(plan) {
    return plan && Object.keys(plan).length === 3 &&
      ["preserve", "create_if_absent"].includes(plan.action) &&
      validHash(plan.template_sha256) && validHash(plan.content_sha256) &&
      (plan.action !== "preserve" || (plan.template_sha256 === null && plan.content_sha256 === null)) &&
      (plan.action !== "create_if_absent" || (plan.template_sha256 !== null && plan.content_sha256 !== null));
  }
  function validDay(day) {
    if (typeof day !== "string" || day.length !== 10 || Number(day.slice(0,4)) < 100 ||
        !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(day)) return false;
    const d = new Date(day + "T00:00:00Z");
    return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === day;
  }
  function valid(r) {
    if (!r || Object.keys(r).length !== 8 || r.version !== 1 || r.kind !== "periodic_dry_run" ||
        !validDay(r.date_jst) || r.can_execute !== false || !reasons.has(r.reason)) return false;
    if (r.status === "preview_ready") return r.reason === "pair_planned" && validPlan(r.daily) && validPlan(r.monthly);
    return r.status === "preview_blocked" && r.reason !== "pair_planned" && r.daily === null && r.monthly === null;
  }
  function clear(message) { status.textContent = message; }
  button.addEventListener("click", async function () {
    if (busy) return;
    busy = true; button.disabled = true; clear("試算中…");
    try {
      const local = {mode:"same-origin", credentials:"same-origin", cache:"no-store", redirect:"error"};
      const sessionResponse = await fetch("/api/v1/operation-session", {...local, method:"GET", signal:AbortSignal.timeout(10000)});
      if (!sessionResponse || sessionResponse.status !== 200) throw new Error();
      const session = await sessionResponse.json();
      if (!session || session.version !== 1 || session.authority !== "preview_only" ||
          session.can_execute !== false || typeof session.csrf_token !== "string" ||
          !/^[0-9a-f]{112}$/.test(session.csrf_token)) throw new Error();
      const response = await fetch("/api/v1/periodic/previews", {
        ...local, method:"POST", signal:AbortSignal.timeout(30000),
        headers: {"Content-Type":"application/json", "X-Obsidian-CSRF":session.csrf_token},
        body: "{}"
      });
      if (!response || response.status !== 200) throw new Error();
      const result = await response.json();
      if (!valid(result)) throw new Error();
      if (result.status === "preview_ready") {
        const action = p => p.action === "preserve" ? "既存を保持する候補" : "未存在のため作成候補";
        clear(`JST ${result.date_jst} · 明示的な試算 · 書込なし · 設定不変。日次: ${action(result.daily)} · 月次: ${action(result.monthly)}。` +
          "観測時点の案であり、作成の確認や実行許可ではありません。");
      } else {
        clear("試算できませんでした（" + result.reason + "）。書込なし・設定不変。");
      }
    } catch (_) {
      clear("試算結果を確認できませんでした。書込なし・設定不変。");
    } finally {
      busy = false; button.disabled = false;
    }
  });
  button.disabled = false;
}());
