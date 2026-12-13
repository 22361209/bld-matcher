import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

import {
  parseQuoteEditPayload,
  parseQuoteFilterState,
  quoteDeleteConfirmation,
  quoteFilterOptionState,
} from "../../static/pages/quotes.js";


test("a stale form keeps the draft and original version, and deletion waits for confirmation", async () => {
  const listeners = {};
  const requests = [];
  const location = { href: "https://example.test/quotes?q=1", reload: () => assert.fail("unexpected reload") };
  class Form {
    dataset = {};
    action = "/quotes/7/edit";
    fields = { remark: "我的修改", version: "3" };
    hasAttribute() { return false; }
    setAttribute() {}
    removeAttribute() {}
    querySelector(selector) { return selector === "[data-versioned-edit]" ? this.fields : null; }
    append(message) { this.feedback = message; }
  }
  const source = readFileSync(new URL("../../static/components/versioned_form.js", import.meta.url), "utf8");
  vm.runInNewContext(source, {
    URL,
    HTMLFormElement: Form,
    FormData: class { constructor(form) { Object.assign(this, form.fields); } },
    document: {
      createElement: () => ({
        dataset: {}, setAttribute() {}, scrollIntoView() {}, append(link) { this.link = link; },
      }),
    },
    window: { location, addEventListener: (name, handler) => { listeners[name] = handler; } },
    fetch: async (action, request) => {
      requests.push([action, request.body.version]);
      return { ok: false, status: 409, json: async () => ({ ok: false, error: "报价已更新" }) };
    },
  });
  const form = new Form();
  const event = { target: form, preventDefault() {} };
  await listeners.submit(event);
  assert.deepEqual(form.fields, { remark: "我的修改", version: "3" });
  assert.match(form.feedback.textContent, /报价已更新.*输入已保留/);
  assert.equal(form.feedback.link.href, location.href);
  assert.equal(form.feedback.link.target, "_blank");
  const submitter = { hasAttribute: () => true, formAction: "/quotes/7/delete" };
  await listeners.submit({ ...event, submitter, defaultPrevented: true });
  assert.equal(requests.length, 1);
  await listeners.submit({ ...event, submitter });
  assert.deepEqual(requests, [["/quotes/7/edit", "3"], ["/quotes/7/delete", "3"]]);
});


test("product saves keep their upload and choose redirect or embedded parent, leaving delete to the browser", async () => {
  const listeners = {};
  const messages = [];
  const destinations = [];
  const file = { name: "preview.jpg" };
  const result = { ok: true, message: "已保存", redirect_url: "/products" };
  const origin = "https://example.test";
  const location = { href: origin + "/product?embedded=1", origin, assign: (url) => destinations.push(url) };
  class ProductForm {
    action = "/product/save";
    dataset = {};
    embedded = "1";
    // The hidden field and delete buttons share a name. In a real browser the
    // resulting RadioNodeList has no checked radio and therefore an empty value.
    elements = { namedItem: () => ({ length: 2, value: "" }) };
    hasAttribute(name) { return name === "data-versioned-product"; }
    querySelector() { return null; }
    setAttribute() {}
    removeAttribute() {}
    append(feedback) { this.feedback = feedback; }
  }
  vm.runInNewContext(readFileSync(new URL("../../static/components/versioned_form.js", import.meta.url), "utf8"), {
    URL,
    HTMLFormElement: ProductForm,
    FormData: class extends Map {
      constructor(form) {
        super([["product_image_1", file]]);
        if (form.embedded) this.set("embedded", form.embedded);
      }
    },
    document: {
      createElement: () => ({
        dataset: {}, setAttribute() {}, scrollIntoView() {}, append(link) { this.link = link; },
      }),
    },
    window: {
      location, addEventListener: (name, handler) => { listeners[name] = handler; },
      parent: { postMessage: (message, target) => messages.push([message.type, message.message, target]) },
    },
    fetch: async (action, request) => {
      assert.equal(request.body.get("product_image_1"), file);
      assert.equal(action, "/product/save");
      return { ok: result.ok, json: async () => result };
    },
  });
  const form = new ProductForm();
  await listeners.submit({ target: form, submitter: { hasAttribute: () => true } });
  assert.equal(messages.length, 0);
  result.ok = false;
  result.error = "产品已变更";
  await listeners.submit({ target: form, preventDefault() {} });
  assert.match(form.feedback.textContent, /产品已变更.*输入已保留/);
  assert.equal(form.feedback.link.href, origin + "/product");
  assert.equal(messages.length, 0);
  assert.deepEqual(destinations, []);
  result.ok = true;
  await listeners.submit({ target: form, preventDefault() {} });
  assert.deepEqual(messages, [["bld:product-mutated", "已保存", origin]]);
  assert.deepEqual(destinations, []);
  form.embedded = "";
  await listeners.submit({ target: form, preventDefault() {} });
  assert.deepEqual(destinations, [origin + "/products"]);
});


test("quote edit payload preserves special characters and only accepts matching mutation URLs", () => {
  const special = `客户 </script><script>alert('x')</script> & "quoted"`;
  const payload = parseQuoteEditPayload(JSON.stringify({
    id: 42,
    version: 7,
    customer_name: special,
    bld_no: "BLD<&>'\"",
    customer_product_code: "客户编码 & < >",
    tax_price: 12.34,
    net_price: null,
    currency: "USD",
    quote_date: "2026-08-08",
    remark: special,
    edit_url: "/quotes/42/edit",
    delete_url: "/quotes/42/delete",
  }));

  assert.equal(payload.customer_name, special);
  assert.equal(payload.remark, special);
  const linked = parseQuoteEditPayload({ ...payload, drawing_count: 2, drawing_version: "links" });
  assert.equal(linked.drawing_version, "links");
  assert.match(quoteDeleteConfirmation(linked), /解除 2 条图纸关联，保留图纸文件/);
  assert.equal(payload.net_price, "");
  assert.equal(payload.tax_price, "12.34");
  assert.equal(payload.edit_url, "/quotes/42/edit");
  assert.equal(payload.delete_url, "/quotes/42/delete");
  assert.equal(
    quoteDeleteConfirmation(payload),
    `确认删除这条报价记录（${special} / BLD<&>'\" / 2026-08-08）？删除后不能恢复。`,
  );

  assert.equal(parseQuoteEditPayload('{"id":42,"version":7,"edit_url":"https://evil.example/quotes/42/edit"}'), null);
  assert.equal(parseQuoteEditPayload('{"id":42,"version":7,"edit_url":"/quotes/41/edit"}'), null);
  assert.equal(parseQuoteEditPayload("not-json"), null);
});


test("quote edit payload defaults unsupported legacy currency like the former select markup", () => {
  const payload = parseQuoteEditPayload({
    id: 1,
    version: 0,
    currency: "JPY",
    edit_url: "/quotes/1/edit",
  });
  assert.equal(payload.currency, "CNY");
  assert.equal(payload.delete_url, "");
});


test("lazy quote filter state preserves server candidate order and selection semantics", () => {
  const state = parseQuoteFilterState(JSON.stringify({
    options: {
      customer_name: [
        { value: "乙", label: "客户乙", count: 8 },
        { value: "甲", label: "客户甲", count: 3 },
      ],
      currency: [
        { value: "USD", label: "USD", count: 4 },
        { value: "CNY", label: "CNY", count: 2 },
      ],
    },
    selected: { customer_name: ["甲"] },
  }));

  assert.deepEqual(quoteFilterOptionState(state, "customer_name"), [
    { value: "乙", label: "客户乙", count: 8, checked: false },
    { value: "甲", label: "客户甲", count: 3, checked: true },
  ]);
  assert.deepEqual(quoteFilterOptionState(state, "currency"), [
    { value: "USD", label: "USD", count: 4, checked: true },
    { value: "CNY", label: "CNY", count: 2, checked: true },
  ]);
  assert.deepEqual(quoteFilterOptionState(state, "missing"), []);
});


test("malformed filter JSON fails closed to an empty candidate state", () => {
  assert.deepEqual(parseQuoteFilterState("{"), { options: {}, selected: {} });
});
