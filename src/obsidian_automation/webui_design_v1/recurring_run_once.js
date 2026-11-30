(function () {
  "use strict";
  const validDay = NoteRunOnce.validDay;
  const phases = new Map([["queued","accepted"], ["running","checking"], ["interrupted","interrupted"]]);
  const labels = {
    queued:"受付済み（待機中）", running:"実行中", interrupted:"中断（結果未確認）",
    complete:"対象日の確認完了", recovery_only:"過去の作成記録を照合（対象日の一括実行は未確認）",
    limited:"上限で停止（未完了）", blocked:"実行条件を満たさず停止", conflict:"競合", unconfirmed:"結果未確認"
  };
  const otherReasons = new Set([
    "disabled", "inventory_provider_unverified", "invalid_today", "jobs_busy", "recurring_window_expired",
    "recurring_create_unqualified", "current_work_remaining", "recurring_batch_unavailable", "incomplete_inventory",
    "inventory_changed", "pending_target_missing_or_ambiguous", "occurrence_outside_recovery_window",
    "recurring_intent_limit", "recurring_inputs_changed", "duplicate_recurring_uid", "destination_conflict",
    "different_content", "recurring_intent_changed", "pending_scope_changed", "required_inventory_directory_missing",
    "task_template_revision_mismatch", "recurring_batch_not_confirmed"
  ]);
  const count = n => Number.isInteger(n) && n >= 0 && n <= 2048;
  function validResult({status, reason, planned, preserved, created, reconciled}) {
    if (!Object.hasOwn(labels, status)) return false;
    if (phases.has(status)) {
      return reason === phases.get(status) && [planned,preserved,created,reconciled].every(n => n === null);
    }
    if (![preserved,created,reconciled].every(count) || created + reconciled > 8) return false;
    const checked = preserved + created + reconciled;
    if (planned === null ? preserved + created !== 0 : !count(planned) || checked > planned) return false;
    if (status === "complete") return reason === "current_occurrences_checked" && planned === checked;
    if (status === "recovery_only") return reason === "pending_intents_reconciled" && planned === null && reconciled > 0;
    if (reason === "source_unavailable" || reason === "date_changed") {
      return status === "blocked" && planned === null && checked === 0;
    }
    if (reason === "recurring_result_unverified") return status === "unconfirmed" && planned === null && checked === 0;
    return otherReasons.has(reason);
  }
  function describe(r) {
    if (Object.keys(r).length !== 8 || typeof r.status !== "string" || !validResult(r)) return null;
    let message = `このIDの実行記録: ${labels[r.status]} · JST ${r.date_jst}`;
    if (!phases.has(r.status)) {
      message += ` · 対象: ${r.planned === null ? "未確認" : r.planned} · 既存保持: ${r.preserved}` +
                 ` · 新規作成を確認: ${r.created} · 照合: ${r.reconciled}`;
    }
    if (r.status === "queued" || r.status === "running") message += "。受付は作成成功ではありません。同じIDで照会してください。";
    if (["interrupted","conflict","unconfirmed"].includes(r.status)) message += "。別のIDで再送せず、元の記録を確認してください。";
    if (["inventory_provider_unverified","recurring_create_unqualified"].includes(r.reason)) message += "。接続先の条件が未検証です。";
    const canNew = ["complete","recovery_only"].includes(r.status) ||
      (r.status === "limited" && r.reason === "current_work_remaining") ||
      (r.status === "blocked" && r.planned === null && !r.reconciled &&
       ["jobs_busy","date_changed","source_unavailable","inventory_provider_unverified","recurring_create_unqualified"].includes(r.reason));
    return {message, canNew};
  }
  NoteRunOnce.mount({prefix:"recurring", api:"/api/v1/recurring", targetKey:"date_jst", validTarget:validDay, describe});
}());
