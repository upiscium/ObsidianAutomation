(function () {
  "use strict";
  const validMonth = s => typeof s === "string" && s.length === 7 &&
    /^[0-9]{4}-(0[1-9]|1[0-2])$/.test(s) && Number(s.slice(0,4)) >= 100;
  const labels = {
    queued:"待機中", running:"実行中", confirmed:"確認済み", incomplete:"未完了",
    interrupted:"中断（結果未確認）", not_attempted:"未試行", checking:"確認中", posted_verified:"計上を読み戻し確認",
    reconciled:"既存記録と照合（一致）", unchanged:"追加なし", precondition_failed:"事前条件不一致",
    conflict:"競合", unconfirmed:"未確認", blocked:"ブロック"
  };
  function receiptValid(r) {
    if (!Number.isInteger(r.verified_count) || r.verified_count < 0 || r.verified_count > 512 ||
        typeof r.reason !== "string" || !/^[a-z_]{1,64}$/.test(r.reason)) return false;
    if (r.status === "confirmed") return (
      (r.verified_count >= 1 && ((r.posting === "posted_verified" && r.reason === "matching_readback") ||
        (r.posting === "reconciled" && ["matching_readback","matching_expense_lines"].includes(r.reason)))) ||
      (r.verified_count === 0 && r.posting === "unchanged" && r.reason === "no_unposted_entries"));
    if (r.verified_count !== 0) return false;
    return (r.status === "queued" && r.posting === "not_attempted" && r.reason === "accepted") ||
      (r.status === "running" && r.posting === "checking" && r.reason === "checking") ||
      (r.status === "interrupted" && r.posting === "unconfirmed" && r.reason === "interrupted") ||
      (r.status === "incomplete" && (
        (r.posting === "precondition_failed" && r.reason === "fresh_plan_required") ||
        (r.posting === "conflict" && r.reason === "partial_or_different_postings") ||
        ["blocked","unconfirmed"].includes(r.posting)));
  }
  function describe(r) {
    if (!receiptValid(r)) return null;
    const canNew = r.status === "confirmed" || (r.status === "incomplete" && ["blocked","precondition_failed"].includes(r.posting));
    let message = "このIDの実行記録: " + labels[r.status] + " · 計上: " + labels[r.posting] + " · 確認件数: " + r.verified_count;
    if (r.status === "confirmed") message += "。実行時の結果です。照会で月次ノートを再読込することはありません。";
    if (r.status === "queued" || r.status === "running") message += "。受付は計上成功ではありません。同じIDで照会してください。";
    if (["inventory_provider_unverified","subscription_update_unqualified"].includes(r.reason)) message += "。接続先の書込条件が未検証です。";
    if (r.reason === "monthly_not_a_regular_file") message += "。対象月の月次ノートを確認してください。自動作成はしません。";
    if (r.reason === "fx_quote_unavailable") message += "。為替レートを取得できなかったため、計上しませんでした。";
    if (r.status === "interrupted" || ["conflict","unconfirmed"].includes(r.posting)) message += "。別のIDで再送せず、元の記録を確認してください。";
    return {message, canNew};
  }
  NoteRunOnce.mount({prefix:"subscription", api:"/api/v1/subscriptions", targetKey:"target_month",
    targetInput:"target-month", validTarget:validMonth, describe});
}());
