// Rendered into the existing public Core entrypoint. This module never submits a request.
const FEATURE = '__FEATURE__';

module.exports = async function coreRunOnce(tp, targetMonth = null, options = {}) {
  const NoticeCtor = tp?.obsidian?.Notice ?? globalThis.Notice;
  const refuse = text => {
    if (typeof NoticeCtor === "function") new NoticeCtor(text, 8000);
    return {status:"not_submitted"};
  };
  if (!["recurring", "subscription"].includes(FEATURE) || options?.automatic || options?.silent)
    return {status:"not_submitted"}; // never turn a Startup invocation into a manual action
  const app = tp?.app ?? globalThis.app;
  try {
    if (typeof NoticeCtor !== "function" || !app?.loadLocalStorage || !app.saveLocalStorage)
      return refuse("未送信です。端末の接続先設定を利用できません。");
    const key = "oa596-dashboard-origin"; // Obsidian App instance: per-device, per-Vault, not a synced note
    let origin = app.loadLocalStorage(key);
    const first = origin == null;
    if (first) origin = await tp.system.prompt("この Vault 用 Automation の LAN/VPN 接続先（http://IPv4:ポート）");
    if (origin == null) return refuse("キャンセルしました。未送信です。");
    if (!privateOrigin(origin)) return refuse("接続先を検証できません。未送信です。");
    let month = "";
    if (FEATURE === "subscription") {
      const forced = globalThis.__subscriptionSyncTargetMonth;
      const explicit = targetMonth ?? forced;
      const hint = explicit != null ? suggestedMonth(explicit) :
        suggestedMonth(app.workspace?.getActiveFile?.()?.basename) || suggestedMonth(tp.file?.title) ||
        suggestedMonth(new Date());
      if (explicit != null && !hint) return refuse("指定月が不正です。未送信です。");
      const selected = await tp.system.prompt("計上する月（YYYY-MM）を確認してください", hint || "");
      if (selected == null) return refuse("キャンセルしました。未送信です。");
      month = asMonth(selected);
      if (!month) return refuse("対象月が不正です。未送信です。");
    }
    if (first) {
      const current = app.loadLocalStorage(key); // another command may have finished prompting first
      if (current == null) app.saveLocalStorage(key, origin);
    }
    if (app.loadLocalStorage(key) !== origin) return refuse("接続先が変わりました。未送信です。");
    const a = document.createElement("a");
    a.href = origin + (FEATURE === "recurring" ? "/core/recurring" : "/core/subscriptions#" + month);
    a.target = "_blank"; a.rel = "noopener noreferrer";
    a.textContent = `${origin} で ${FEATURE === "recurring" ? "Generate" : "Sync " + month} を確認`;
    const notice = document.createDocumentFragment();
    notice.append("まだ未送信です。Run Once を押すまでは実行しません。応答が不明なら同じIDで照会してください。 ", a);
    new NoticeCtor(notice, 0); // a user click opens a top-level Dashboard, never an Obsidian-origin POST
    return {status:"awaiting_confirmation"};
  } catch (_) {
    return refuse("確認画面を準備できませんでした。未送信です。端末側では実行しません。");
  }
};

function privateOrigin(value) {
  if (typeof value !== "string" || value.length > 40) return false;
  // Match the Dashboard's literal numeric bind address. No hostnames, credentials, normalized aliases or paths.
  const m = /^http:\/\/(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3}):([1-9]\d{0,4})$/.exec(value);
  if (!m || m[0] !== value || +m[5] > 65535 || +m[5] === 80) return false;
  if (!m.slice(1,5).every(n => String(+n) === n && +n <= 255)) return false;
  const [a,b,c,d] = m.slice(1,5).map(Number);
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) ||
    (a === 127 && b === 0 && c === 0 && d === 1);
}
function asMonth(s) {
  const m = typeof s === "string" && /^(\d{4})-(0?[1-9]|1[0-2])$/.exec(s);
  return m && m[0] === s && +m[1] >= 100 ? m[1] + "-" + m[2].padStart(2,"0") : null;
}
function suggestedMonth(value) {
  // Core also accepts a month embedded in a Daily/title, a Date, or a Luxon date.
  // Only the normalized month is suggested; nothing is sent before confirmation.
  if (value instanceof Date && Number.isFinite(value.getTime()))
    return asMonth(`${String(value.getFullYear()).padStart(4,"0")}-${value.getMonth()+1}`);
  if (typeof value?.toFormat === "function") return asMonth(value.toFormat("yyyy-MM"));
  const match = typeof value === "string" && /(\d{4}-\d{1,2})/.exec(value);
  return match ? asMonth(match[1]) : null;
}
