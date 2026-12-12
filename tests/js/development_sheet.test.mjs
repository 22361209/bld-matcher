import assert from "node:assert/strict";
import test from "node:test";

test("worksheet keeps the draft and unload warning until the server confirms the save", async (t) => {
  const controls = {
    "[data-sheet-body]": {rows: [], addEventListener() {}},
    "[data-sheet-save]": {},
    "[data-sheet-feedback]": {},
    "[data-sheet-empty]": {},
  };
  const listeners = {};
  const register = (key, listener) => { listeners[key] = listener; };
  const form = {
    dataset: {editable: "true", maxRows: "500", maxRowsChars: "256000"},
    action: "/development/worksheets",
    elements: {rows: {}},
    addEventListener: register,
    querySelector: selector => controls[selector],
    setAttribute() {}, removeAttribute() {},
  };
  let destination;
  const original = {FormData, fetch, window: globalThis.window, document: globalThis.document};
  t.after(() => Object.assign(globalThis, original));
  globalThis.document = {body: {dataset: {page: "development.sheet"}}, querySelector: () => form};
  globalThis.window = {addEventListener: register, location: {assign(url) { destination = url; }}};
  globalThis.FormData = class extends Map {
    constructor(form) { super([["rows", form.elements.rows.value], ["notes", "未保存备注"]]); }
  };
  await import("../../static/pages/development_sheet.js");
  listeners.input({target: {dataset: {}}});
  const warns = () => {
    const event = new Event("beforeunload", {cancelable: true});
    listeners.beforeunload(event);
    return event.defaultPrevented;
  };
  let respond;
  globalThis.fetch = (_, request) => {
    assert.equal(request.body.get("notes"), "未保存备注");
    return new Promise(resolve => { respond = resolve; });
  };
  const submit = () => listeners.submit({preventDefault() {}});
  const pending = submit();
  assert.equal(warns(), true);
  respond({ok: false, json: async () => ({error: "版本变化"})});
  await pending;
  assert.equal(destination, undefined);
  assert.equal(controls["[data-sheet-feedback]"].textContent, "版本变化");
  assert.equal(controls["[data-sheet-save]"].disabled, false);
  assert.equal(form.inert, false);
  assert.equal(warns(), true);
  const retry = submit();
  respond({ok: true, json: async () => ({ok: true, url: "/development/saved"})});
  await retry;
  assert.equal(destination, "/development/saved");
  assert.equal(warns(), false);
});
