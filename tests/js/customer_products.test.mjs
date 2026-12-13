import assert from "node:assert/strict";
import test from "node:test";

import {
  assignCustomerDrawingFile,
  customerDrawingDropError,
  isCustomerDrawingFileName,
} from "../../static/pages/customer_products.js";


test("customer drawing filename accepts supported formats case-insensitively", () => {
  for (const name of ["drawing.pdf", "来图.PNG", "photo.jpg", "photo.JPEG", "render.webp"]) {
    assert.equal(isCustomerDrawingFileName(name), true, name);
  }
});


test("customer drawing filename rejects unsupported or misleading names", () => {
  for (const name of ["drawing.docx", "drawing.pdf.exe", "drawing", "", null]) {
    assert.equal(isCustomerDrawingFileName(name), false, String(name));
  }
});


test("drop assignment stores the selected file", () => {
  const file = { name: "drawing.pdf" };
  const input = { files: [] };
  const droppedFiles = [file];
  assert.equal(assignCustomerDrawingFile(input, file, droppedFiles, undefined), true);
  assert.equal(input.files, droppedFiles);
});


test("multi-file drop is explicitly rejected and clears the existing selection", () => {
  const first = { name: "drawing.pdf" };
  const second = { name: "drawing-2.pdf" };
  const input = {
    files: [{ name: "old.pdf" }],
    set value(nextValue) {
      if (nextValue === "") this.files = [];
    },
  };
  const droppedFiles = [first, second];

  assert.equal(customerDrawingDropError(droppedFiles), "每次只能拖入一份图纸，请重新选择。");
  assert.equal(assignCustomerDrawingFile(input, first, droppedFiles, undefined), false);
  assert.deepEqual(input.files, []);
});


test("drop validation reports unsupported or missing files", () => {
  assert.equal(customerDrawingDropError([{ name: "drawing.docx" }]), "仅支持 PDF、PNG、JPG、WEBP 图纸。");
  assert.equal(customerDrawingDropError([]), "仅支持 PDF、PNG、JPG、WEBP 图纸。");
});


test("drawing version popup rejects multiple dropped files with the shared validator", () => {
  const droppedFiles = [{ name: "bld-v1.pdf" }, { name: "bld-v2.pdf" }];
  const error = customerDrawingDropError(droppedFiles);

  assert.equal(error, "每次只能拖入一份图纸，请重新选择。");
  assert.notEqual(error, "");
});


test("drop assignment falls back to DataTransfer construction", () => {
  const file = { name: "drawing.pdf" };
  const input = { files: [] };
  class FakeDataTransfer {
    constructor() {
      const files = [];
      this.items = { add: (item) => files.push(item) };
      this.files = files;
    }
  }
  assert.equal(assignCustomerDrawingFile(input, file, null, FakeDataTransfer), true);
  assert.equal(input.files[0], file);
});


test("drop assignment fails safely when DataTransfer is unavailable or input rejects assignment", () => {
  const file = { name: "drawing.pdf" };
  assert.equal(assignCustomerDrawingFile({ files: [] }, file, null, undefined), false);
  class FakeDataTransfer {
    constructor() {
      this.items = { add() {} };
      this.files = [file];
    }
  }
  const input = {};
  Object.defineProperty(input, "files", { set() { throw new TypeError("readonly"); } });
  assert.equal(assignCustomerDrawingFile(input, file, null, FakeDataTransfer), false);
});

test("a late drawing response cannot change another product's preview, download or current version", async t => {
  class Element {
    constructor(dataset = {}) {
      this.dataset = dataset;
      this.listeners = {};
      this.children = {};
      this.classList = { add() {}, remove() {}, toggle() {}, contains: () => true };
    }
    querySelector(selector) { return this.children[selector] || null; }
    querySelectorAll() { return []; }
    addEventListener(event, fn) { this.listeners[event] = fn; }
    closest(selector) { return selector === "[data-open-drawing-modal]" ? this : null; }
    setAttribute() {}
    removeAttribute(name) { delete this[name]; }
    appendChild(child) { this.lastChild = child; }
    prepend(child) { this.badge = child; }
  }
  class Link extends Element {}
  const doc = new Element();
  const modal = new Element();
  const stage = new Element();
  const caption = new Element();
  const download = new Link();
  const next = new Element();
  const setCurrent = new Element();
  class Input extends Element {}
  const fileInput = new Input();
  const uploadStatus = new Element();
  doc.body = new Element({ page: "customers.detail" });
  doc.createElement = () => new Element();
  doc.children["[data-customer-drawing-modal]"] = modal;
  modal.children = {
    "[data-drawing-stage]": stage, "[data-drawing-caption]": caption,
    "[data-drawing-next]": next, "[data-drawing-download]": download,
    "[data-drawing-set-current]": setCurrent,
    "[data-drawing-file-input]": fileInput, "[data-drawing-intake]": new Element(),
    "[data-drawing-upload-status]": uploadStatus,
  };
  const mocks = { document: doc, HTMLElement: Element, HTMLInputElement: Input, HTMLAnchorElement: Link };
  Object.assign(globalThis, mocks);
  t.after(() => Object.keys(mocks).forEach(key => { delete globalThis[key]; }));
  const pending = new Map();
  const changes = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    if (init.method === "POST") {
      changes.push([url, init.body.get("file_id"), init.body.get("version_no"), init.body.get("version")]);
      return { ok: false, status: 409, json: async () => ({ ok: false }) };
    }
    // Deliberately resolve the old response even if the transport has been aborted.
    return new Promise(resolve => pending.set(url, resolve));
  });
  await import("../../static/pages/customer_products.js?test-async");
  const open = id => doc.listeners.click({ target: new Element({
    productId: String(id), bldNo: "K" + id, kindLabel: "客户图纸", kind: "customer",
    versionsUrl: "versions/" + id, currentUrl: "current/" + id, uploadUrl: "upload/" + id,
  }) });
  const close = () => doc.listeners.keydown({ key: "Escape" });
  const show = async id => {
    pending.get("versions/" + id)({ ok: true, json: async () => ({
      ok: true, kind: "customer", product_id: id, bld_no: "K" + id, version: "revision-" + id,
      versions: [2, 1].map(n => ({
        version_no: n, file_id: id * 10 + n, is_current: n === 2, revision_label: "K" + id + "-" + n,
        content_type: "application/pdf", previewable: true, preview_url: id + "/preview/" + n,
        download_url: id + "/download/" + n,
      })),
    }) });
    await new Promise(resolve => setImmediate(resolve));
  };
  open(1);
  close();
  open(2);
  await show(2);
  await show(1);
  assert.match(caption.textContent, /K2-2/);
  assert.equal(stage.lastChild.src, "2/preview/2");
  assert.equal(download.href, "2/download/2");
  next.listeners.click();
  await setCurrent.listeners.click();
  assert.deepEqual(changes, [["current/2", "21", "1", "revision-2"]]);
  fileInput.value = "old.pdf";
  fileInput.files = [new File(["old"], "old.pdf", { type: "application/pdf" })];
  fileInput.listeners.change();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(changes.at(-1), ["upload/2", null, null, "revision-2"]);
  assert.equal(fileInput.value, "old.pdf");
  assert.match(uploadStatus.textContent, /保留所选文件 old.pdf/);
  close();
  assert.ok(download.hidden);
  assert.equal(download.href, undefined);
  assert.ok(setCurrent.hidden);
});
