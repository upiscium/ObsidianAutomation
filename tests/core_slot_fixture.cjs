"use strict";

// Small deterministic IndexedDB-shaped fixture. Database rows are shared by
// all handles, while readwrite transactions are serialized and commit atomically.
module.exports = function fakeIndexedDB(rows = new Map()) {
  let tail = Promise.resolve();
  const storeNames = new Set();
  function request() { return {result:undefined, error:null, onsuccess:null, onerror:null}; }
  function fire(req, type, extra = {}) {
    const handler = req[`on${type}`];
    if (handler) handler.call(req, {target:req, ...extra});
  }
  function open(name, version) {
    const req = request();
    queueMicrotask(() => {
      req.result = makeDB(name, version);
      if (!storeNames.size) fire(req, "upgradeneeded", {oldVersion:0});
      fire(req, "success");
    });
    return req;
  }
  function makeDB(name, version) {
    let db;
    const objectStoreNames = {
      contains: value => storeNames.has(value),
      get length() { return storeNames.size; },
      item: index => [...storeNames][index] || null
    };
    db = {
      name, version, objectStoreNames, onversionchange:null,
      createObjectStore(storeName, options = {}) {
        if (storeNames.has(storeName)) throw new Error("object store already exists");
        storeNames.add(storeName);
        const keyPath = options.keyPath;
        return {name:storeName, keyPath};
      },
      transaction(storeName, mode, options) {
        if (!storeNames.has(storeName)) throw new Error("missing object store");
        if (!["readonly", "readwrite"].includes(mode)) throw new Error("invalid transaction mode");
        return makeTransaction(storeName, mode, options);
      },
      close() {}
    };
    return db;
  }
  function makeTransaction(storeName, mode, options) {
    const tx = {error:null, oncomplete:null, onabort:null, onerror:null};
    let aborted = false, started = false, completed = false;
    const writes = [], previous = tail;
    let resolveDone;
    const done = new Promise(resolve => { resolveDone = resolve; });
    function abort() {
      if (completed) return;
      aborted = true;
      if (started) finish();
    }
    function finish() {
      if (completed) return;
      completed = true;
      if (!aborted) for (const write of writes) write();
      queueMicrotask(() => { fire(tx, aborted ? "abort" : "complete"); resolveDone(); });
    }
    const store = {
      keyPath:"feature",
      get(key) {
        const req = request();
        previous.then(() => {
          started = true;
          queueMicrotask(() => {
            if (aborted) { finish(); return; }
            req.result = rows.get(key);
            fire(req, "success");
            queueMicrotask(finish);
          });
        });
        return req;
      },
      add(value) {
        if (mode !== "readwrite") throw new Error("readonly transaction");
        writes.push(() => {
          if (rows.has(value.feature)) throw new Error("ConstraintError");
          rows.set(value.feature, value);
        });
      },
      put(value) {
        if (mode !== "readwrite") throw new Error("readonly transaction");
        writes.push(() => rows.set(value.feature, value));
      },
      delete(key) {
        if (mode !== "readwrite") throw new Error("readonly transaction");
        writes.push(() => rows.delete(key));
      }
    };
    tx.objectStore = name => {
      if (name !== storeName) throw new Error("wrong store");
      return store;
    };
    tx.abort = abort;
    tail = done;
    return tx;
  }
  return {open, rows};
};
