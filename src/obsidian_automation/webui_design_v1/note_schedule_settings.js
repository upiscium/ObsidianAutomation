// Local settings only. The mounted feature supplies its receipt contract, never an execution callback.
(function () {
  "use strict";
  const routes = Object.freeze({periodic:"/api/v1/periodic/settings", recurring:"/api/v1/recurring/settings",
    subscription:"/api/v1/subscriptions/settings"});
  const modes = ["off", "dry_run", "on"];
  const keys = (value, fields) => value !== null && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === fields.length && fields.every(k=>Object.hasOwn(value, k));
  const time = value => typeof value === "string" && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(value);
  const interval = n => Number.isSafeInteger(n) && n >= 60 && n <= 86400 && n % 60 === 0 && 86400 % n === 0;
  const stamp = s => typeof s === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{6})?\+00:00$/.test(s)
    && !Number.isNaN(Date.parse(s)) && new Date(s).toISOString().slice(0,19) === s.slice(0,19);
  function receiptHeader(r) {
    return ["on","dry_run","legacy"].includes(r.mode) && stamp(r.admitted_at) && typeof r.date_jst === "string"
      && new Date(Date.parse(r.admitted_at) + 9 * 3600000).toISOString().slice(0,10) === r.date_jst
      && (r.confirmed_at === null || (stamp(r.confirmed_at) && Date.parse(r.confirmed_at) >= Date.parse(r.admitted_at)));
  }
  function mount(feature, validReceipt, describe) {
    if (!Object.hasOwn(routes,feature)) return;
    const route = routes[feature], e = {};
    for (const k of ["load","save","mode","anchor","interval","status","history"]) {
      e[k] = document.getElementById(feature + "-settings-" + k);
      if (!e[k]) return;
    }
    let busy = false, current = null;
    function controls() {
      e.load.disabled = busy;
      e.mode.disabled = e.anchor.disabled = e.interval.disabled = e.save.disabled = busy || !current;
    }
    function clear(message) {
      current = null; e.history.textContent = ""; e.status.textContent = message; controls();
    }
    function valid(d) {
      if (!keys(d, ["version","feature","timezone","revision","mode","effective_mode","source_state",
        "can_dry_run","can_enable_on","anchor_local_time","interval_seconds","next_due_at","last_attempted","last_verified"])
        || d.version !== 1 || d.feature !== feature || d.timezone !== "Asia/Tokyo" ||
        typeof d.revision !== "string" || !/^[a-f0-9]{64}$/.test(d.revision) ||
        !modes.includes(d.mode) || !modes.includes(d.effective_mode) ||
        !["available","unavailable","rearm_required"].includes(d.source_state) ||
        typeof d.can_dry_run !== "boolean" || typeof d.can_enable_on !== "boolean" ||
        !time(d.anchor_local_time) || !interval(d.interval_seconds) ||
        (d.last_attempted !== null && !validReceipt(d.last_attempted,false)) ||
        (d.last_verified !== null && !validReceipt(d.last_verified,true))) return false;
      if (d.source_state !== "available" && (d.can_dry_run || d.can_enable_on || d.last_attempted || d.last_verified)) return false;
      if (d.effective_mode === "off") return d.next_due_at === null;
      return d.mode === d.effective_mode && stamp(d.next_due_at) && (d.mode === "on" ? d.can_enable_on : d.can_dry_run);
    }
    function render(d) {
      if (!valid(d)) throw Error();
      current = d;
      e.mode.value = d.mode; e.anchor.value = d.anchor_local_time; e.interval.value = String(d.interval_seconds);
      for (const [mode, allowed] of [["off",true],["on",d.can_enable_on],["dry_run",d.can_dry_run]]) {
        const option = e.mode.querySelector(`option[value="${mode}"]`);
        if (option) option.disabled = !allowed;
      }
      e.status.textContent = `保存済み: ${d.mode} · 有効状態: ${d.effective_mode} · 次回予定: ${d.next_due_at || "なし"} · ${d.source_state}`;
      e.history.textContent = `最終試行: ${d.last_attempted ? describe(d.last_attempted) : "なし"}。最終確認: ${d.last_verified ? describe(d.last_verified) : "なし"}。`;
    }
    async function request(path, options) {
      const r = await fetch(path, {mode:"same-origin", credentials:"same-origin", redirect:"error", cache:"no-store",
        signal:AbortSignal.timeout(10000), ...options});
      if (!r || r.status !== 200) throw Error();
      return r.json();
    }
    e.load.addEventListener("click", async () => {
      if (busy) return;
      busy = true; clear("読み込み中…");
      try { render(await request(route,{method:"GET"})); }
      catch (_) { clear("設定を確認できませんでした。明示的に再読み込みしてください。"); }
      finally { busy = false; controls(); }
    });
    e.save.addEventListener("click", async () => {
      if (busy || !current) return;
      const mode = e.mode.value, anchor = e.anchor.value, n = Number(e.interval.value);
      if (!modes.includes(mode) || !time(anchor) || !interval(n)) { e.status.textContent="設定値を確認してください。"; return; }
      if ((mode === "on" && !current.can_enable_on) || (mode === "dry_run" && !current.can_dry_run)) {
        e.status.textContent="この設定は現在許可されていません。再読み込みしてください。"; return;
      }
      const payload = {revision:current.revision,mode,anchor_local_time:anchor,interval_seconds:n};
      busy = true; clear("保存中…");
      try {
        const s = await request("/api/v1/operation-session",{method:"GET"});
        if (!s || s.version !== 1 || s.can_execute !== false || typeof s.csrf_token !== "string" ||
            !/^[0-9a-f]{112}$/.test(s.csrf_token)) throw Error();
        const d = await request(route, {method:"POST",headers:{"Content-Type":"application/json","X-Obsidian-CSRF":s.csrf_token},
          body:JSON.stringify(payload)});
        if (!d || d.mode !== mode || d.anchor_local_time !== anchor || d.interval_seconds !== n) throw Error();
        render(d);
      } catch (_) {
        clear("保存結果を確認できませんでした。保存の再試行は行いません。明示的に再読み込みしてください。");
      } finally { busy = false; controls(); }
    });
    controls(); // no implicit GET, CSRF issue or save
  }
  globalThis.NoteScheduleSettings = Object.freeze({mount, keys, receiptHeader});
}());
