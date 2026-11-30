(function () {
  "use strict";
  const panel = globalThis.NoteScheduleSettings;
  if (!panel) return;
  const verified = ["preserved","created_verified","reconciled"], failed = ["blocked","conflict","unconfirmed"];
  const attempted = [...verified,...failed], actions = ["preserve","create_if_absent"];
  const before = ["date_changed","source_unavailable","jobs_busy"];
  const phase = ["queued","running","interrupted","skipped","deferred_busy","date_changed","source_unavailable"];
  const roleReasons = ["role_not_confirmed","provider_create_unqualified","monthly_posting_pending",
    "template_revision_mismatch","different_content","not_observed","pending_scope_changed","readback_changed",
    "put_rejected","provider_unverified"];
  const veto = ["jobs_busy","source_unavailable","date_changed","inventory_provider_unverified","pending_create_intent",
    "monthly_posting_pending","preview_intent_state_unavailable","preview_inputs_changed","destination_conflict",
    "role_unavailable","template_unavailable","template_revision_mismatch","inventory_unverified","preview_unavailable"];
  function valid(r, onlyVerified) {
    if (!panel.keys(r,["mode","date_jst","admitted_at","confirmed_at","status","reason","daily","monthly"]) ||
        !panel.receiptHeader(r)) return false;
    const {daily,monthly,reason,status,mode} = r;
    if (status === "confirmed") return r.confirmed_at !== null && mode !== "dry_run" &&
      reason === "current_pair_checked" && verified.includes(daily) && verified.includes(monthly);
    if (onlyVerified || r.confirmed_at !== null) return false;
    if (status === "preview_ready") return mode === "dry_run" && reason === "pair_planned" && actions.includes(daily) && actions.includes(monthly);
    if (status === "preview_blocked") return mode === "dry_run" && veto.includes(reason) && daily === null && monthly === null;
    if (phase.includes(status) && reason === null) return daily === null && monthly === null;
    if (mode === "dry_run") return false;
    if (status === "incomplete" || (["date_changed","source_unavailable"].includes(status) && reason === status)) {
      if (before.includes(reason)) return monthly === "not_attempted" && [...attempted,"not_attempted"].includes(daily)
        && (reason !== "jobs_busy" || daily === "not_attempted");
      return roleReasons.includes(reason) && attempted.includes(daily) && attempted.includes(monthly)
        && (failed.includes(daily) || failed.includes(monthly));
    }
    return false;
  }
  const roles = {preserve:"保持予定",create_if_absent:"作成候補",preserved:"保持確認済み",created_verified:"作成確認済み",
    reconciled:"照合済み",blocked:"阻止",conflict:"競合",unconfirmed:"未確認",not_attempted:"未試行"};
  panel.mount("periodic", valid, r => {
    const values = [r.daily,r.monthly];
    const count = r.status === "preview_ready" ? ` · 作成候補 ${values.filter(v=>v === "create_if_absent").length} 件` :
      r.status === "confirmed" ? ` · 新規作成確認 ${values.filter(v=>v === "created_verified").length} 件` : "";
    const mode = r.mode === "dry_run" ? "試算" : r.mode === "legacy" ? "旧形式" : "有効";
    return `受付 ${r.admitted_at} · ${mode} · ${r.status}${r.reason ? " ("+r.reason+")" : ""} · ` +
      `日次 ${r.date_jst} JST: ${roles[r.daily] || "未確定"} · 月次 ${r.date_jst.slice(0,7)}: ${roles[r.monthly] || "未確定"}${count}` +
      (r.confirmed_at ? ` · 確認 ${r.confirmed_at}` : " · 未確認");
  });
}());
