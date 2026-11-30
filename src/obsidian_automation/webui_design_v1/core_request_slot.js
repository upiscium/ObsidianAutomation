// A closed/reopened Core link is a NEW tab. sessionStorage is not a cross-tab claim.
(function (root) {
  "use strict";
  const storeName = "request_slots";
  function open(feature) {
    if (!["recurring","subscription"].includes(feature)) return Promise.reject(Error("unknown_feature"));
    const key = feature === "recurring" ? "date_jst" : "target_month";
    const marker = p => {
      if (!p || typeof p !== "object" || Array.isArray(p) || Object.keys(p).length !== 2 ||
          !Object.hasOwn(p, "request_id") || !Object.hasOwn(p, key) ||
          typeof p.request_id !== "string" || p.request_id.length !== 32 || !/^[0-9a-f]{32}$/.test(p.request_id)) return null;
      const v = p[key];
      if (key === "date_jst" ? !(v === null || root.NoteRunOnce.validDay(v)) :
        !(typeof v === "string" && v.length === 7 && /^\d{4}-(?:0[1-9]|1[012])$/.test(v) && +v.slice(0,4) >= 100)) return null;
      return {request_id:p.request_id, [key]:v};
    };
    const same = (a,b) => a && b && a.request_id === b.request_id && a[key] === b[key];
    return new Promise((resolve, reject) => {
      const request = root.indexedDB.open("dashboard-core-request-slots", 1);
      let failed = false;
      const fail = () => { failed = true; reject(Error("slot_unavailable")); };
      request.onerror = request.onblocked = fail;
      request.onupgradeneeded = event => {
        if (failed || event.oldVersion !== 0 || request.result.objectStoreNames.length !== 0) {
          request.transaction.abort(); fail(); return;
        }
        request.result.createObjectStore(storeName, {keyPath:"feature"});
      };
      request.onsuccess = () => {
        const db = request.result;
        if (failed || db.objectStoreNames.length !== 1 || !db.objectStoreNames.contains(storeName)) {
          db.close(); fail(); return;
        }
        db.onversionchange = () => db.close();
        function transact(mode, operation) {
          return new Promise((ok, bad) => {
            const tx = db.transaction(storeName, mode, {durability:"strict"});
            let result;
            tx.oncomplete = () => ok(result); // only a committed claim permits a POST
            tx.onabort = tx.onerror = () => bad(Error("slot_unavailable"));
            const store = tx.objectStore(storeName);
            if (store.keyPath !== "feature") { tx.abort(); return; }
            const read = store.get(feature);
            read.onsuccess = () => {
              try {
                const row = read.result;
                let current = null;
                if (row !== undefined) {
                  if (!row || row.feature !== feature || Object.keys(row).length !== 2 || !(current = marker(row.value)))
                    throw Error("invalid_slot");
                }
                result = operation(store, current);
              } catch (_) { tx.abort(); }
            };
          });
        }
        resolve(Object.freeze({
          read: () => transact("readonly", (_,cur) => cur),
          claim(p) {
            const value = marker(p);
            if (!value) return Promise.resolve(false);
            return transact("readwrite", (s,cur) => {
              if (cur) return false;
              s.add({feature,value}); return true;
            });
          },
          bind(expected, bound) {
            const from = marker(expected), value = marker(bound);
            if (!from || !value || from.request_id !== value.request_id || value[key] === null ||
                (from[key] !== null && from[key] !== value[key])) return Promise.resolve(false);
            return transact("readwrite", (s,cur) => {
              if (same(cur,value)) return true;
              if (!same(cur,from)) return false;
              s.put({feature,value}); return true;
            });
          },
          clear(expected) {
            const from = marker(expected);
            return transact("readwrite", (s,cur) => {
              if (!same(cur,from)) return false;
              s.delete(feature); return true;
            });
          }
        }));
      };
    });
  }
  root.CoreRequestSlots = Object.freeze({open});
}(globalThis));
