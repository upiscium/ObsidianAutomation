(function () {
  "use strict";
  const panel = globalThis.NoteScheduleSettings;
  if (!panel) return;
  const counts = ["planned","preserved","created","reconciled","candidates","existing"];
  const phases = ["queued","running","interrupted","skipped","deferred_busy","date_changed","source_unavailable"];
  const veto = ["jobs_busy","source_unavailable","date_changed","inventory_provider_unverified","pending_recurring_intent",
    "preview_intent_state_unavailable","preview_inputs_changed","inventory_unverified","duplicate_recurring_uid",
    "destination_conflict","task_template_revision_mismatch","recurring_parent_not_writable","preview_unavailable"];
  const other = ["disabled","inventory_provider_unverified","invalid_today","jobs_busy","recurring_window_expired",
    "recurring_create_unqualified","current_work_remaining","recurring_batch_unavailable","incomplete_inventory",
    "inventory_changed","pending_target_missing_or_ambiguous","occurrence_outside_recovery_window","recurring_intent_limit",
    "recurring_inputs_changed","duplicate_recurring_uid","destination_conflict","different_content","recurring_intent_changed",
    "pending_scope_changed","required_inventory_directory_missing","task_template_revision_mismatch","recurring_batch_not_confirmed"];
  const count = n=>Number.isSafeInteger(n) && n >= 0 && n <= 2048;
  function valid(r, onlyVerified) {
    if (!panel.keys(r,["mode","date_jst","admitted_at","confirmed_at","status","reason",...counts]) || !panel.receiptHeader(r)) return false;
    const {status,reason,planned,preserved,created,reconciled,candidates,existing} = r;
    const confirmed = status === "complete" || status === "recovery_only";
    if ((r.confirmed_at !== null) !== confirmed || (onlyVerified && !confirmed)) return false;
    if (phases.includes(status)) return reason === null && counts.every(k=>r[k] === null);
    if (r.mode === "dry_run") {
      if ([planned,preserved,created,reconciled].some(v=>v !== null)) return false;
      if (status === "preview_ready") return reason === "current_occurrences_planned" && count(candidates) && count(existing) && candidates + existing <= 2048;
      return status === "preview_blocked" && veto.includes(reason) && candidates === null && existing === null;
    }
    if (candidates !== null || existing !== null || ![preserved,created,reconciled].every(count) || created+reconciled > 8) return false;
    if (planned === null ? preserved+created !== 0 : !count(planned) || preserved+created+reconciled > planned) return false;
    if (status === "complete") return reason === "current_occurrences_checked" && planned === preserved+created+reconciled;
    if (status === "recovery_only") return reason === "pending_intents_reconciled" && planned === null && reconciled > 0;
    if (!["blocked","conflict","limited","unconfirmed"].includes(status)) return false;
    if (reason === "date_changed" || reason === "source_unavailable") return status === "blocked" && planned === null && !reconciled;
    if (reason === "recurring_result_unverified") return status === "unconfirmed" && planned === null && !reconciled;
    return other.includes(reason);
  }
  panel.mount("recurring", valid, r => {
    const label = `受付 ${r.admitted_at} · ${r.date_jst} JST · ${r.status}${r.reason ? " ("+r.reason+")" : ""}`;
    if (r.status === "preview_ready") return `${label} · 試算: 作成候補 ${r.candidates} 件、既存 Task ${r.existing} 件（書込なし）`;
    if (r.status === "recovery_only") return `${label} · 過去の intent ${r.reconciled} 件を照合（当日バッチの完了ではありません） · 確認 ${r.confirmed_at}`;
    if (r.created === null) return `${label} · ${r.status === "preview_blocked" ? "試算できませんでした" : "結果未確定"}`;
    return `${label} · 対象 ${r.planned ?? "未確定"}、保持 ${r.preserved}、作成確認 ${r.created}、照合 ${r.reconciled}` +
      (r.confirmed_at ? ` · 確認 ${r.confirmed_at}` : " · バッチ未確認");
  });
}());
