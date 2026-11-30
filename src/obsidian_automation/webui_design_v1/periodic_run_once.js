(function () {
  "use strict";
  const phases = new Map([["queued","accepted"],["running","checking"],["interrupted","interrupted"]]);
  const verified = new Set(["preserved","created_verified","reconciled"]);
  const roles = new Set(["preserved","created_verified","reconciled","blocked","conflict","unconfirmed","not_attempted"]);
  const reasons = new Set(["role_not_confirmed","provider_create_unqualified","monthly_posting_pending",
    "template_revision_mismatch","different_content","not_observed","pending_scope_changed","readback_changed",
    "put_rejected","provider_unverified"]);
  function valid(r) {
    if (!r || Object.keys(r).length !== 6 || !NoteRunOnce.validDay(r.date_jst) ||
        typeof r.request_id !== "string" || !/^[0-9a-f]{32}$/.test(r.request_id) || typeof r.status !== "string" ||
        !["queued","running","interrupted","confirmed","incomplete"].includes(r.status) ||
        !["daily","monthly"].every(k => r[k] === null || roles.has(r[k]))) return false;
    if (phases.has(r.status)) return r.reason === phases.get(r.status) && r.daily === null && r.monthly === null;
    if (r.status === "confirmed") return r.reason === "current_pair_checked" && verified.has(r.daily) && verified.has(r.monthly);
    if (r.reason === "jobs_busy") return r.daily === "not_attempted" && r.monthly === "not_attempted";
    if (["source_unavailable","date_changed"].includes(r.reason)) {
      return r.monthly === "not_attempted" && ["not_attempted","preserved","created_verified","reconciled","blocked","conflict","unconfirmed"].includes(r.daily);
    }
    return reasons.has(r.reason) && r.daily !== null && r.monthly !== null &&
      r.daily !== "not_attempted" && r.monthly !== "not_attempted" &&
      (!verified.has(r.daily) || !verified.has(r.monthly));
  }
  function describe(r) {
    if (!valid(r)) return null;
    const names = {preserved:"既存ノートを確認",created_verified:"新規作成を確認",reconciled:"作成記録を照合",
      blocked:"停止",conflict:"競合",unconfirmed:"結果未確認",not_attempted:"未試行"};
    const statuses = {queued:"待機中",running:"実行中",interrupted:"中断（結果未確認）",confirmed:"両方を確認",incomplete:"未完了"};
    let message = `このIDの履歴記録: ${statuses[r.status]} · JST ${r.date_jst} · 日次: ${r.daily ? names[r.daily] : "—"}` +
                  ` · 月次: ${r.monthly ? names[r.monthly] : "—"}`;
    if (r.status === "queued" || r.status === "running") message += "。受付は作成成功ではありません。同じIDで照会してください。";
    if (r.status === "confirmed") message += "。両方の結果を確認した時点の履歴です。";
    if (r.status === "confirmed" || r.status === "incomplete") {
      const pair = [r.daily,r.monthly];
      message += ` · 作成を確認: ${pair.filter(s => s === "created_verified").length} 件` +
        ` · 既存保持: ${pair.filter(s => s === "preserved").length} 件 · 照合: ${pair.filter(s => s === "reconciled").length} 件`;
    }
    const cleanRefusal = r.status === "incomplete" && ["jobs_busy","source_unavailable","date_changed"].includes(r.reason) &&
      r.daily === "not_attempted" && r.monthly === "not_attempted";
    if (r.status === "incomplete") message += "。理由: " + r.reason;  // closed codes only
    if (cleanRefusal) message += "。どちらも開始していません。";
    else if (r.status === "interrupted" || r.status === "incomplete") message += "。別のIDで再送せず、記録を確認してください。";
    return {message, canNew:r.status === "confirmed" || cleanRefusal};
  }
  NoteRunOnce.mount({prefix:"periodic", api:"/api/v1/periodic", targetKey:"date_jst",
    validTarget:NoteRunOnce.validDay, describe});
}());
