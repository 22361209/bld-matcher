import assert from "node:assert/strict";
import test from "node:test";

import { setupExcelSaveLinks } from "../../static/components/quote_excel_links.js";
import { chooseExcelDestination, saveExcelResponse } from "../../static/components/excel_save.js";
import { setupInquiryDownloadForm } from "../../static/pages/inquiry_result_downloads.js";

const GENERATED_URL = "/match/download";
const WRITE_URL = "/match/write-quotes";
const ATTACHMENT_URL = "/download/quote/one.xlsx";
const RECORD_URL = "/quotes?quote_no=Q123";
const BOOK = Uint8Array.from([0x50, 0x4b, 3, 4, 0, 0xff, 0x10]);

function attachment(bytes = BOOK) {
  return new Response(bytes, { headers: {
    "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "Content-Disposition": 'attachment; filename="one.xlsx"',
  } });
}

test("the file picker preserves XLS type and a cancelled native picker uses no fallback", async () => {
  const win = {
    isSecureContext: true,
    async showSaveFilePicker(options) {
      assert.match(options.suggestedName, /\.xls$/);
      assert.deepEqual(options.types[0].accept, { "application/vnd.ms-excel": [".xls"] });
      throw new DOMException("User cancelled", "AbortError");
    },
    confirm() { assert.fail("A cancelled picker must not prompt to download another way"); },
  };
  assert.equal(await chooseExcelDestination(win, "中文询价.xls"), null);
});

test("a failed Excel stream aborts the writer without committing the partial file", async () => {
  const actions = [];
  const win = {
    isSecureContext: true,
    async showSaveFilePicker() {
      return { async createWritable() {
        return {
          async write() { actions.push("write"); throw new Error("disk unavailable"); },
          async close() { actions.push("close"); },
          async abort() { actions.push("abort"); },
        };
      } };
    },
  };
  const destination = await chooseExcelDestination(win, "one.xlsx");
  await assert.rejects(saveExcelResponse(destination, attachment()));
  assert.deepEqual(actions, ["write", "abort"]);
});

class FormControl {
  constructor() {
    this.dataset = {};
    this.children = [];
    this.listeners = new Map();
    this.disabled = false;
    this.classList = { add() {}, remove() {} };
  }
  addEventListener(type, listener) { this.listeners.set(type, listener); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  reportValidity() { return true; }
  setCustomValidity() {}
  focus() {}
}

test("opening inquiry history renders both download links for each distinct stored file", async (t) => {
  class Cell extends FormControl {
    appendChild(child) { this.append(child); }
  }
  const rows = new Cell();
  const drawer = new FormControl();
  drawer.dataset.historyUrl = "/history-files";
  drawer.querySelector = selector => selector === "[data-history-rows]" ? rows : null;
  const globals = {
    HTMLElement: Cell, HTMLFormElement: class {}, HTMLInputElement: class {},
    window: { location: { origin: "http://nas.test" } },
    document: {
      querySelector: () => null,
      querySelectorAll: selector => selector === "[data-history-loader]" ? [drawer] : [],
      createElement: () => new Cell(),
      addEventListener() {},
    },
  };
  Object.assign(globalThis, globals);
  t.after(() => { for (const name of Object.keys(globals)) delete globalThis[name]; });
  const files = ["first", "second"].map(dir => ({
    name: "报价(1).xls", download_url: `/download/${dir}/%E6%8A%A5%E4%BB%B7(1).xls`,
  }));
  t.mock.method(globalThis, "fetch", async () => Response.json({ rows: files }));
  await import("../../static/pages/home.js");
  drawer.open = true;
  drawer.listeners.get("toggle")();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(rows.children.length, files.length);
  rows.children.forEach((row, index) => {
    const links = row.children.flatMap(cell => cell.children);
    assert.deepEqual(links.map(link => link.textContent), [files[index].name, "下载"]);
    for (const link of links) {
      assert.equal(link.href, files[index].download_url);
      assert.equal(link.dataset.saveQuoteExcel, undefined);
    }
  });
});

function downloadForm({ writeAccess = true, secure = false, respond, choosePrices } = {}) {
  const form = new FormControl();
  const download = new FormControl();
  const write = writeAccess ? new FormControl() : null;
  const customer = writeAccess ? new FormControl() : null;
  const status = new FormControl();
  const recovery = writeAccess ? new FormControl() : null;
  const requests = [];
  const downloads = [];
  const navigations = [];
  const createLink = () => {
    const link = new FormControl();
    link.click = () => downloads.push([link.href, link.download]);
    return link;
  };
  const generatedLink = createLink();
  const doc = new FormControl();
  doc.createElement = tag => tag === "a" ? createLink() : new FormControl();
  if (choosePrices) {
    const dialog = new FormControl();
    const message = new FormControl();
    const groups = new FormControl();
    dialog.querySelector = selector => selector === "[data-quote-price-groups]" ? groups : message;
    dialog.showModal = () => {
      dialog.returnValue = choosePrices(groups.children, message.textContent);
      dialog.listeners.get("close")();
    };
    doc.getElementById = id => id === "inquiry-quote-prices" ? dialog : null;
  }
  const win = {
    isSecureContext: secure,
    showSaveFilePicker: secure ? () => assert.fail("unexpected save picker") : undefined,
    confirm() { assert.fail("unexpected manual save prompt"); },
    FormData: class extends Map { constructor(source) { super(); assert.equal(source, form); } },
    location: { assign: url => navigations.push(url) },
    async fetch(url, options) {
      requests.push([url, options?.method || "GET"]);
      assert.equal(options?.headers?.Accept, "application/json");
      assert.ok(options.body instanceof win.FormData);
      if (respond) return respond(options.body);
      return Response.json({
        ok: true, download_url: ATTACHMENT_URL, download_filename: "one.xlsx", quotes_url: RECORD_URL,
      });
    },
  };
  doc.defaultView = win;
  form.ownerDocument = win.document = doc;
  form.action = GENERATED_URL;
  form.dataset.quotesUrl = "/quotes";
  const controls = new Map([
    ["[data-write-quotes-submit]", write], ["[data-download-only-submit]", download],
    ["input[name='customer_name']", customer], ["[data-submit-wait-message]", status],
    ["[data-generated-excel-link]", generatedLink], ["[data-quote-recovery]", recovery],
  ]);
  form.querySelector = selector => controls.get(selector) ?? null;
  if (write) {
    write.formAction = WRITE_URL;
    customer.value = "示例客户";
  }
  setupInquiryDownloadForm(form, { validate: () => true });
  const submit = (submitter = download) => {
    const event = { submitter, preventDefault() { this.defaultPrevented = true; } };
    const completed = form.listeners.get("submit")(event);
    assert.equal(event.defaultPrevented, true, "must prevent the native form POST synchronously");
    return completed;
  };
  return { submit, download, write, customer, recovery, requests, downloads, navigations, status };
}

for (const [label, writeAccess, secure] of [
  ["HTTP download", true, false], ["secure download", true, true], ["read-only confirmation", false, false],
]) {
  test(label + " starts a normal browser attachment download from one submit", async () => {
    const form = downloadForm({ writeAccess, secure });
    await form.submit();
    assert.deepEqual(form.requests, [[GENERATED_URL, "POST"]]);
    assert.deepEqual(form.downloads, [[ATTACHMENT_URL, "one.xlsx"]]);
    assert.match(form.status.textContent, /下载/);
    assert.doesNotMatch(form.status.textContent, /已保存/);
  });
}

test("a double submit writes one quote, downloads its attachment once, and keeps the receipt available", async () => {
  let finishWrite;
  const result = new Promise(resolve => { finishWrite = resolve; });
  const form = downloadForm({ respond: () => result });
  const pending = form.submit(form.write);
  await form.submit(form.write);
  assert.equal(form.write.disabled, true);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
  assert.deepEqual(form.downloads, []);
  finishWrite(Response.json({
    ok: true, download_url: ATTACHMENT_URL, download_filename: "one.xlsx", quotes_url: RECORD_URL,
  }));
  await pending;
  await form.submit(form.write);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
  assert.deepEqual(form.downloads, [[ATTACHMENT_URL, "one.xlsx"]]);
  assert.equal(form.write.disabled, true);
  assert.equal(form.download.disabled, false);
  assert.match(form.status.textContent, /已写入/);
  assert.doesNotMatch(form.status.textContent, /已保存/);
  assert.deepEqual(form.navigations, []);
  assert.equal(form.recovery.hidden, false);
  const links = form.recovery.children.filter(node => node?.href);
  assert.ok(links.some(link => link.href === RECORD_URL));
  const retry = links.find(link => link.href === ATTACHMENT_URL && link.download === "one.xlsx");
  assert.ok(retry);
  assert.equal(retry.dataset.saveQuoteExcel, undefined, "the shared manual-save handler must not intercept a retry");
  retry.click();
  assert.deepEqual(form.downloads, [[ATTACHMENT_URL, "one.xlsx"], [ATTACHMENT_URL, "one.xlsx"]]);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
});

test("an unconfirmed write offers the records page and blocks a duplicate quote", async () => {
  const form = downloadForm({ respond: () => { throw new TypeError("response lost"); } });
  await form.submit(form.write);
  await form.submit(form.write);
  assert.equal(form.write.disabled, true);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
  assert.deepEqual(form.downloads, []);
  assert.match(form.status.textContent, /未能确认/);
  assert.ok(form.recovery.children.some(link => link?.href === "/quotes"));
});

function quoteConflict() {
  return Response.json({
    ok: false, error: "请逐组确认。",
    price_conflicts: ["A", "B"].map((code, index) => ({
      key: "key-" + code, bld_no: "KWQ01", customer_product_code: code,
      options: ["80.00", "90.00"].map((price, i) => {
        const source = `sheet:1:row:${2 + index * 2 + i}`;
        return { value: source, label: "含税单价 " + price, sources: [source] };
      }),
    })),
  }, { status: 409 });
}

test("quote conflicts require a choice per group before writing and downloading once", async () => {
  const submissions = [];
  const form = downloadForm({
    respond: body => {
      submissions.push(body.get("quote_price_choices"));
      if (submissions.length === 1) return quoteConflict();
      return Response.json({ ok: true, download_url: ATTACHMENT_URL, download_filename: "one.xlsx", quotes_url: RECORD_URL });
    },
    choosePrices(groups, message) {
      assert.equal(message, "请逐组确认。");
      assert.equal(form.write.disabled, true);
      assert.equal(form.downloads.length, 0);
      assert.equal(groups.length, 2);
      assert.match(groups[0].children[0].textContent, /KWQ01.*A/);
      assert.match(groups[0].children[1].children[1].textContent, /80.00.*表 1 第 2 行/);
      assert.equal(groups[1].children[3].children[1].textContent, "全部保留");
      for (const group of groups) {
        const inputs = group.children.slice(1).map(label => label.children[0]);
        assert.ok(inputs.every(input => input.type === "radio" && input.required && !input.checked));
      }
      groups[0].children[2].children[0].checked = true;
      groups[1].children[3].children[0].checked = true;
      return "confirm";
    },
  });
  await form.submit(form.write);
  await form.submit(form.write);
  assert.deepEqual(submissions, [undefined, JSON.stringify({ "key-A": "sheet:1:row:3", "key-B": "all" })]);
  assert.deepEqual(form.downloads, [[ATTACHMENT_URL, "one.xlsx"]]);
  assert.equal(form.write.disabled, true);
});

test("cancelling price choices leaves the quote unlocked and downloads nothing", async () => {
  const form = downloadForm({ respond: quoteConflict, choosePrices: () => "cancel" });
  await form.submit(form.write);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
  assert.equal(form.write.disabled, false);
  assert.deepEqual(form.downloads, []);
  assert.match(form.status.textContent, /未写入/);
});

test("a confirmed write without an attachment still points to that quote and stays locked", async () => {
  const form = downloadForm({ respond: () => Response.json({ ok: true, quotes_url: RECORD_URL }) });
  await form.submit(form.write);
  await form.submit(form.write);
  assert.deepEqual(form.requests, [[WRITE_URL, "POST"]]);
  assert.deepEqual(form.downloads, []);
  assert.equal(form.write.disabled, true);
  assert.match(form.status.textContent, /已写入/);
  assert.ok(form.recovery.children.some(link => link?.href === RECORD_URL));
});

test("a rejected generation can be retried without starting an invalid download", async () => {
  const responses = [
    Response.json({ ok: false, error: "导出失败" }, { status: 400 }),
    Response.json({ ok: true, download_url: ATTACHMENT_URL, download_filename: "one.xlsx" }),
  ];
  const form = downloadForm({ respond: () => responses.shift() });
  await form.submit();
  assert.deepEqual(form.downloads, []);
  assert.match(form.status.textContent, /导出失败/);
  assert.equal(form.download.disabled, false);
  await form.submit();
  assert.deepEqual(form.downloads, [[ATTACHMENT_URL, "one.xlsx"]]);
  assert.deepEqual(form.requests, [[GENERATED_URL, "POST"], [GENERATED_URL, "POST"]]);
});

test("a missing customer prevents writing a quote or starting a download", async () => {
  const form = downloadForm();
  form.customer.value = " ";
  await form.submit(form.write);
  assert.deepEqual(form.requests, []);
  assert.deepEqual(form.downloads, []);
  assert.match(form.status.textContent, /客户/);
});

test("a stored quote attachment link can still save the original bytes through the native picker", async () => {
  const doc = new FormControl();
  const link = new FormControl();
  link.href = ATTACHMENT_URL;
  link.dataset.saveQuoteExcel = "one.xlsx";
  let saved;
  doc.defaultView = {
    async showSaveFilePicker() { return { createWritable: async () => ({
      async write(blob) { saved = new Uint8Array(await blob.arrayBuffer()); }, async close() {},
    }) }; },
    async fetch(url) { assert.equal(url, ATTACHMENT_URL); return attachment(); },
  };
  setupExcelSaveLinks(doc);
  await doc.listeners.get("click")({ target: { closest: () => link }, preventDefault() {} });
  assert.deepEqual(saved, BOOK);
});

test("the fallback exposes the received file as a manual save link, without starting another download", async () => {
  const link = new FormControl();
  const button = new FormControl();
  const dialog = new FormControl();
  let displayed;
  const shown = new Promise(resolve => { displayed = resolve; });
  dialog.querySelector = selector => selector === "a" ? link : button;
  dialog.showModal = displayed;
  dialog.remove = () => {};
  link.click = () => assert.fail("save location must be chosen by the user");
  let received;
  let revoked;
  const win = {
    confirm: () => true,
    document: {
      getElementById: () => ({ content: { firstElementChild: { cloneNode: () => dialog } } }),
      body: { append: element => assert.equal(element, dialog) },
    },
    URL: {
      createObjectURL(blob) { received = blob; return "blob:test/one"; },
      revokeObjectURL(url) { revoked = url; },
    },
  };
  const destination = await chooseExcelDestination(win, "one.xlsx");
  const saving = saveExcelResponse(destination, attachment());
  await shown;
  assert.equal(link.href, "blob:test/one");
  assert.equal(link.download, "one.xlsx");
  assert.deepEqual(new Uint8Array(await received.arrayBuffer()), BOOK);
  assert.equal(revoked, undefined);
  dialog.listeners.get("close")();
  await saving;
  assert.equal(revoked, "blob:test/one");
});
