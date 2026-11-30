(function (root) {
  "use strict";
  const validId = s => typeof s === "string" && s.length === 32 && /^[0-9a-f]{32}$/.test(s);
  function validDay(s) {
    if (typeof s !== "string" || s.length !== 10 || !/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(s) ||
        Number(s.slice(0,4)) < 100) return false;
    const d = new Date(s + "T00:00:00Z");
    return Number.isFinite(d.valueOf()) && d.toISOString().slice(0,10) === s;
  }
  const safe = (method, url, body, headers) => fetch(url, {
    method, mode:"same-origin", credentials:"same-origin", cache:"no-store", redirect:"error",
    signal:AbortSignal.timeout(10000), headers:headers || {},
    ...(body === undefined ? {} : {body:JSON.stringify(body)})
  });

  // Each adapter supplies a fixed route, target contract and receipt presentation.
  // A server-assigned target is null BEFORE admission and is never put in a POST.
  function mount({prefix, api, targetKey, targetInput, validTarget, describe}) {
    const $ = suffix => document.getElementById(`${prefix}-${suffix}`);
    const id = $("request-id"), target = targetInput ? $(targetInput) : null;
    const run = $("run"), lookup = $("lookup"), fresh = $("new-operation"), generate = $("generate-id");
    const key = `${prefix}-run-once-pending`;
    const corePage = root.location?.pathname?.startsWith("/core/") === true;
    const corePath = prefix === "recurring" ? "/core/recurring" : prefix === "subscription" ? "/core/subscriptions" : null;
    let pending = null, busy = corePage, storageOK = true, canNew = false, slot = null;
    const message = text => { $("run-status").textContent = text; };
    const updateId = () => { $("visible-id").textContent = "リクエストID: " + (validId(id.value) ? id.value : "未設定"); };
    const input = () => ({request_id:id.value, [targetKey]:targetInput ? target.value : null});
    const valid = p => p && validId(p.request_id) && (validTarget(p[targetKey]) || (!targetInput && p[targetKey] === null));
    function controls() {
      const locked = pending !== null || busy;
      if (target) target.disabled = locked;
      id.disabled = generate.disabled = locked;
      run.disabled = locked || !storageOK;
      lookup.disabled = busy;
      fresh.disabled = busy || !canNew;
    }
    function adopt(value) {
      pending = value; id.value = value.request_id; if (target) target.value = value[targetKey];
      updateId();
    }
    const same = (p,q) => p && q && p.request_id === q.request_id && p[targetKey] === q[targetKey];
    async function remember(value) {
      if (corePage) {
        if (!await slot.claim(value)) {
          const prior = await slot.read();
          if (prior) adopt(prior);
          message("別の画面で準備された要求があります。新規送信せず保存されたIDを確認してください。");
          return false;
        }
      } else sessionStorage.setItem(key, JSON.stringify(value));
      adopt(value); return true;
    }
    async function release() {
      if (corePage) {
        if (!await slot.clear(pending)) throw Error();
      } else sessionStorage.removeItem(key);
      pending = null; canNew = false;
    }
    function storageFailed() {
      storageOK = canNew = false;
      message("保存状態を確認できません。新規送信を停止しました。控えたIDで照会してください。");
    }
    async function show(receipt, expected) {
      const result = receipt && receipt.request_id === expected.request_id && validTarget(receipt[targetKey]) &&
        (expected[targetKey] === null || expected[targetKey] === receipt[targetKey]) && describe(receipt);
      if (!result) { message("応答を検証できません。状態不明です。"); return; }
      // Pin the first server date. Subsequent lookups (including on reload) must match it.
      if (!pending || pending[targetKey] === null) {
        const bound = {request_id:expected.request_id, [targetKey]:receipt[targetKey]};
        if (corePage && storageOK) {
          // Manual GET of a known ID can adopt a receipt, but must never replace another tab's slot.
          const saved = pending ? await slot.bind(pending, bound) : await slot.claim(bound);
          if (!saved && !same(await slot.read(), bound)) { storageFailed(); return; }
        } else if (!corePage) {
          try { sessionStorage.setItem(key, JSON.stringify(bound)); } catch (_) { storageOK = false; }
        }
        adopt(bound);
      }
      canNew = storageOK && result.canNew;
      message(result.message);
    }
    async function lookupCurrent() {
      if (busy) return;
      const expected = pending || input();
      if (!valid(expected)) { message("有効な対象とIDを指定してください。"); return; }
      busy = true; canNew = false; controls();
      try {
        const res = await safe("GET", api + "/requests/" + expected.request_id);
        if (res.status !== 200) {
          message(res.status === 404 ? "記録が見つかりません。未適用の証明ではありません。状態不明です。" : "照会結果不明です。");
          return;
        }
        await show(await res.json(), expected);
      } catch (_) { message("照会結果不明です。"); }
      finally { busy = false; controls(); }
    }
    async function send() {
      if (busy || pending || !storageOK) return;
      const expected = input();
      if (!valid(expected)) { message("対象またはIDの形式が不正です。"); return; }
      busy = true; canNew = false; controls();
      let dispatched = false;
      try {
        try { if (!await remember(expected)) return; }
        catch (_) { storageFailed(); return; }
        message("送信中 · このIDを控えてください。");
        const tokenRes = await safe("GET", "/api/v1/operation-session");
        if (tokenRes.status !== 200) throw Error();
        const session = await tokenRes.json(), token = session.csrf_token;
        if (session.version !== 1 || session.authority !== "preview_only" || session.can_execute !== false ||
            typeof token !== "string" || token.length !== 112 || !/^[0-9a-f]{112}$/.test(token)) throw Error();
        dispatched = true;
        const payload = targetInput ? expected : {request_id:expected.request_id};
        const res = await safe("POST", api + "/runs", payload, {"Content-Type":"application/json","X-Obsidian-CSRF":token});
        const data = await res.json();
        if (res.status === 202 || res.status === 200) {
          if (data.decision !== (res.status === 202 ? "accepted" : "replayed") ||
              (res.status === 202 && data.receipt?.status !== "queued")) throw Error();
          await show(data.receipt, expected);
          return;
        }
        if ((res.status === 400 && data.error === "invalid_request") ||
            (res.status === 403 && ["origin_rejected","csrf_rejected"].includes(data.error)) ||
            (res.status === 409 && ["request_conflict","jobs_busy","receipt_capacity"].includes(data.error))) {
          await release();
          message(data.error === "request_conflict" ? "このIDは別の対象に使われています。元の対象とIDを確認してください。" :
            "この要求は受理されませんでした。設定・入力・ジョブの状態を確認してください。");
          return;
        }
        throw Error();
      } catch (_) {
        if (!dispatched) {
          try { await release(); message("送信の準備ができませんでした。要求は未送信です。"); }
          catch (_) { storageFailed(); }
        }
        else message("送信結果不明です。新しいIDで再送せず照会してください。");
      } finally { busy = false; controls(); }
    }
    function generateId() {
      try {
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        id.value = Array.from(bytes, b => b.toString(16).padStart(2,"0")).join("");
        updateId();
      } catch (_) { message("IDを生成できません。既知のIDでの照会は可能です。"); }
    }
    generate.addEventListener("click", () => { if (!pending && !busy) generateId(); });
    id.addEventListener("input", updateId);
    run.addEventListener("click", send);
    lookup.addEventListener("click", lookupCurrent);
    fresh.addEventListener("click", async () => {
      if (busy || !pending || !canNew) return;
      busy = true; controls();
      try {
        await release(); id.value = ""; if (target) target.value = "";
        if (corePage) generateId();
        updateId(); message("新しい操作を準備しました。まだ送信していません。");
      } catch (_) { storageFailed(); }
      finally { busy = false; controls(); }
    });
    if (corePage) {
      // Fragment is a month suggestion only. No GET, token, POST or implicit replay on navigation.
      // Always select the durable store on these paths, even if its JS failed to load.
      controls();
      (async () => {
        try {
          const hash = root.location.hash;
          const month = hash.slice(1);
          if (corePath !== root.location.pathname || root.location.search || (hash && (!target || !validTarget(month)))) throw Error();
          slot = await root.CoreRequestSlots.open(prefix);
          const prior = await slot.read();
          if (prior !== null) {
            adopt(prior);
            message("前回のIDが保存されています。未送信か結果不明です。同じIDで照会してください。" +
              (target && month && prior[targetKey] !== month ? " 新しく選んだ月には切り替えていません。" : ""));
          } else {
            if (target) target.value = month;
            generateId(); message("未送信です。対象とIDを確認してから実行してください。");
          }
        } catch (_) { storageFailed(); }
        finally { busy = false; controls(); }
      })();
      return;
    }
    try {
      const raw = sessionStorage.getItem(key);
      if (raw !== null) {
        const p = JSON.parse(raw);
        if (!valid(p) || Object.keys(p).length !== 2) throw Error();
        adopt({request_id:p.request_id, [targetKey]:p[targetKey]});
        message("前回の実行記録は同じIDで照会してください。" + (p[targetKey] ? " 対象: " + p[targetKey] : ""));
      }
    } catch (_) { storageOK = false; message("保存状態を確認できません。送信は無効です。ID照会のみ利用できます。"); }
    updateId(); controls();
  }
  root.NoteRunOnce = Object.freeze({mount, validDay});
}(globalThis));
