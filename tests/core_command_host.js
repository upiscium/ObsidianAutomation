// Test-only, in a separate renderer origin. Emulate just the two pinned Templater
// dispatch conventions. The actual public command and patched callable are inputs.
({command, script, name, buttonId, label, mobile, origin}) => {
  const path = "98-System/01-script/" + name + ".js";
  const reads = [];
  const file = {path, extension:"js"};
  const app = {
    vault:{
      getAbstractFileByPath: p => p === path ? file : null,
      read: async f => { if (f !== file) throw Error("unexpected Vault read"); reads.push(f.path); return script; }
      // No local writer, no definition/ledger reader, no Node or native HTTP adapter.
    },
    workspace:{getActiveFile: () => ({basename:"2025-02"})},
    loadLocalStorage:k => localStorage.getItem(k),
    saveLocalStorage:(k,v) => localStorage.setItem(k,v)
  };
  class Notice {
    constructor(content) { document.querySelector("#notice").replaceChildren(content); }
  }
  const mod = {exports:{}};
  if (!mobile) new Function("module", script)(mod);
  const tp = {app, obsidian:{Notice,Platform:{isMobile:mobile}}, user:mobile ? undefined : {[name]:mod.exports},
    system:{prompt:async (question, suggestion) => {
      if (question.includes("接続先")) return origin;
      // Core selects Feb even though the test server's current month is Jan.
      if (suggestion !== "2025-02") throw Error("lost active month");
      return suggestion;
    }}};
  const button = document.querySelector("button");
  button.id = buttonId; button.textContent = label;
  const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
  button.onclick = async () => {
    await new AsyncFunction("tp", command)(tp);
    document.body.dataset.scriptReads = reads.length;
  };
}
