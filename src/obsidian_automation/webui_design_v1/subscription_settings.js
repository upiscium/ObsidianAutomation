(function () {
  "use strict";
  const panel = globalThis.NoteScheduleSettings;
  if (!panel) return;
  const fields = ["mode","date_jst","target_month","admitted_at","confirmed_at","status","reason",
    "monthly","posting","verified_count","monthly_action","planned_count"];
  const phases = ["queued","running","interrupted","skipped","deferred_busy","date_changed","source_unavailable"];
  const blocked = ["jobs_busy","source_unavailable","date_changed","inventory_provider_unverified",
    "pending_monthly_create_intent","pending_subscription_intent","preview_intent_state_unavailable",
    "preview_inputs_changed","inventory_unverified","template_revision_mismatch","monthly_not_updatable",
    "fx_quote_unavailable","missing_fx_quote","invalid_fx_rate","future_fx_quote","stale_fx_quote",
    "duplicate_subscription_id","ambiguous_subscription_key","monthly_target_mismatch","invalid_monthly_type",
    "ambiguous_expense_heading","preview_unavailable"];
  const count = n => Number.isSafeInteger(n) && n >= 0 && n <= 512;
  const monthlyOK = ["preserved","created_verified","reconciled"];
  const failures = ["inventory_provider_unverified","subscription_update_unqualified","inventory_scope_unverified",
    "monthly_prerequisite_conflict","monthly_prerequisite_unconfirmed","monthly_not_updatable","monthly_identity_changed",
    "subscription_registry_changed","incomplete_inventory","inventory_changed","subscription_window_expired",
    "fx_quote_unavailable","missing_fx_quote","fresh_plan_required","partial_or_different_postings","original_body_observed",
    "postings_not_observed","invalid_fx_rate","future_fx_quote","stale_fx_quote","duplicate_subscription_id","empty_manual_batch",
    "monthly_not_a_regular_file","required_inventory_directory_missing","monthly_target_mismatch","invalid_monthly_type",
    "ambiguous_subscription_key","batch_not_confirmed","result_unconfirmed","source_unavailable","date_changed","jobs_busy","job_closed"];
  function valid(r, onlyVerified) {
    if (!panel.keys(r, fields) || !panel.receiptHeader(r) ||
        typeof r.target_month !== "string" || !/^\d{4}-\d\d$/.test(r.target_month) ||
        r.target_month !== r.date_jst.slice(0,7)) return false;
    const {status,reason,monthly,posting,verified_count,monthly_action,planned_count} = r;
    if ((r.confirmed_at !== null) !== (status === "confirmed") || (onlyVerified && status !== "confirmed")) return false;
    if (phases.includes(status))
      return reason === null && [monthly,posting,verified_count,monthly_action,planned_count].every(v=>v === null);
    if (status === "preview_ready")
      return r.mode === "dry_run" && r.confirmed_at === null && reason === "current_month_planned" &&
        monthly === null && posting === null && verified_count === null &&
        ["preserve","create_if_absent"].includes(monthly_action) && count(planned_count);
    if (status === "preview_blocked")
      return r.mode === "dry_run" && r.confirmed_at === null && blocked.includes(reason) &&
        [monthly,posting,verified_count,monthly_action,planned_count].every(v=>v === null);
    if (r.mode === "dry_run" || monthly_action !== null || planned_count !== null || !count(verified_count)) return false;
    if (status === "confirmed") {
      if (!monthlyOK.includes(monthly) && !(monthly === "not_attempted" && posting === "reconciled")) return false;
      if (posting === "unchanged") return verified_count === 0 && reason === "no_unposted_entries";
      return verified_count > 0 && ((posting === "posted_verified" && reason === "matching_readback") ||
        (posting === "reconciled" && ["matching_readback","matching_expense_lines"].includes(reason)));
    }
    if (status !== "incomplete" || verified_count !== 0 ||
        ![...monthlyOK,"not_attempted","blocked","unconfirmed","conflict"].includes(monthly)) return false;
    if (posting === "precondition_failed") return reason === "fresh_plan_required";
    if (posting === "conflict") return reason === "partial_or_different_postings";
    if (posting === "blocked" && ["original_body_observed","postings_not_observed","result_unconfirmed",
      "fresh_plan_required","partial_or_different_postings"].includes(reason)) return false;
    return ["blocked","unconfirmed"].includes(posting) && failures.includes(reason);
  }
  panel.mount("subscription", valid, r => {
    const label = `受付 ${r.admitted_at} · ${r.date_jst} JST · ${r.status}${r.reason ? " ("+r.reason+")" : ""}`;
    if (r.status === "preview_ready")
      return `${label} · 試算: 月 ${r.target_month}、候補 ${r.planned_count} 件、月次操作 ${r.monthly_action}（書込なし）`;
    if (r.status === "preview_blocked") return `${label} · 試算できませんでした`;
    if (phases.includes(r.status)) return `${label} · 結果未確定`;
    const base = `${label} · 月次 ${r.target_month}: ${r.monthly} · `;
    if (r.posting === "reconciled") return base + `元の intent と ${r.verified_count} 件一致（今回の新規計上とは限りません） · 確認 ${r.confirmed_at}`;
    if (r.posting === "unchanged") return base + `未計上分なし（新規 0 件） · 確認 ${r.confirmed_at}`;
    if (r.posting === "posted_verified") return base + `計上確認 ${r.verified_count} 件 · 確認 ${r.confirmed_at}`;
    return base + `${r.posting} · 計上未確認`;
  });
}());
