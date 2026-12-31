/* In-page confirmation in the page's look, in place of window.confirm, which the browser
   draws and no stylesheet reaches. The button names what it does.
   askInPage(text, action) resolves to true (the action) or false (やめる, Esc). */
(() => {
  "use strict";
  globalThis.askInPage = (question, action) => new Promise((resolve) => {
    const make = (tag, props) => Object.assign(document.createElement(tag), props);
    const box = make("dialog", {className: "confirm"});
    const text = make("p", {id: "confirm-text", textContent: question});
    const row = make("div", {className: "actions"});
    const ok = make("button", {type: "button", textContent: action || "OK"});
    const cancel = make("button", {type: "button", textContent: "やめる"});
    box.setAttribute("role", "alertdialog");
    box.setAttribute("aria-labelledby", "confirm-text");
    row.append(ok, cancel);
    box.append(text, row);
    ok.addEventListener("click", () => box.close("ok"));
    cancel.addEventListener("click", () => box.close());
    box.addEventListener("close", () => { box.remove(); resolve(box.returnValue === "ok"); });
    document.body.append(box);
    box.showModal();
  });
})();
