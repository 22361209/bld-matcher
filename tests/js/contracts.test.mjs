import assert from "node:assert/strict";
import test from "node:test";

import { contractPreview, downloadSalesContract, setupContractProductLookup } from "../../static/pages/contracts.js";

test("preview rounds half cents up per line and strips only insignificant price zeros", () => {
  const preview = contractPreview([
    { quantity: "2", unitPrice: "0.002500" },
    { quantity: "0.5", unitPrice: "2.0100" },
    { quantity: "1", unitPrice: "0.0000" },
    { quantity: "", unitPrice: "" },
  ]);
  assert.deepEqual(preview.lines.map((item) => item.unitPrice), ["0.0025", "2.01", "0", ""]);
  assert.deepEqual(preview.lines.map((item) => item.amount), ["0.01", "1.01", "0.00", ""]);
  assert.equal(preview.quantity, "3.5");
  assert.equal(preview.amount, "1.02");
  assert.equal(preview.upper, "壹元零贰分");
});

test("a product just below half a cent never rounds through an intermediate precision", () => {
  const quantity = "0.004" + "9".repeat(80);
  const preview = contractPreview([{ quantity, unitPrice: "1" }]);
  assert.equal(preview.amount, "0.00");
  assert.equal(preview.quantity, quantity);
});

test("preview preserves large amounts, zero separators and foreign currencies", () => {
  const preview = contractPreview([
    { quantity: "1", unitPrice: "100,010,001.06" },
  ]);
  assert.equal(preview.upper, "壹亿零壹万零壹元零陆分");
  const foreign = contractPreview([
    { quantity: "1000", unitPrice: "999999999999.9999" },
  ], "USD");
  assert.equal(foreign.amount, "999,999,999,999,999.90");
  assert.equal(foreign.upper, "");
});

test("invalid or excessive prices cannot be silently included in a partial total", () => {
  for (const value of ["0.00001", "1e-5", "1.00001", "1.5x", "Infinity", "-1"]) {
    const preview = contractPreview([
      { quantity: "1", unitPrice: "1" },
      { quantity: "1", unitPrice: value },
    ]);
    assert.equal(preview.lines[1].unitPrice, value);
    assert.ok(preview.lines[1].priceError);
    assert.equal(preview.amount, "");
    assert.equal(preview.upper, "");
  }
  const overflow = contractPreview([
    { quantity: "1e7", unitPrice: "50000000" },
    { quantity: "1e7", unitPrice: "50000000" },
  ]);
  assert.match(overflow.lines[1].quantityError, /合计金额数值过大/);
  assert.equal(overflow.amount, "");
});

function productForm(t, { sales = true } = {}) {
  const listeners = {};
  const requests = [];
  const totals = [];
  const fields = {
    "[data-purchase-oe]": {
      raw: "",
      get value() { return this.raw; },
      set value(value) { this.raw = value.replace(/[\r\n]/g, ""); }, // Single-line input.
    },
    "[data-purchase-name]": { value: "" },
    "[data-purchase-models]": { value: "" },
  };
  const row = { querySelector: selector => fields[selector] };
  for (const field of Object.values(fields)) field.closest = () => row;
  const code = { value: "", matches: selector => selector === "[data-purchase-bld]", closest: () => row };
  const price = { name: "unit_price[]", value: "", closest: () => row };
  fields['[name="unit_price[]"]'] = price;
  const body = {
    addEventListener: (name, listener) => { listeners[name] = listener; },
    contains: input => input === code,
  };
  t.mock.method(globalThis, "fetch", url => new Promise(resolve => {
    const model = new URL(url, "http://example.test").searchParams.get("bld");
    requests.push((amount, oe = "OE-" + model) => resolve({
      ok: true,
      json: async () => ({
        found: true, bld_no: model, price_cny: amount, oe_no: oe, product_name: model,
      }),
    }));
  }));
  setupContractProductLookup(body, { isSalesContract: sales, syncRows: () => totals.push(price.value) });
  const enter = (target, value) => {
    target.value = value;
    listeners.input({ target });
  };
  const change = value => {
    enter(code, value);
    return listeners.change({ target: code });
  };
  return { code, price, oe: fields["[data-purchase-oe]"], requests, totals, change, enter, blur: () => listeners.blur({ target: code }) };
}

test("invalid thousands grouping never changes a decimal into a larger price or quantity", () => {
  for (const value of ["12,50", "1,2,5", "1,234.5,6", "1,,000", ",100", "1e1,2"]) {
    const preview = contractPreview([{ quantity: value, unitPrice: value }]);
    assert.match(preview.lines[0].priceError, /千分位/);
    assert.match(preview.lines[0].quantityError, /千分位/);
    assert.equal(preview.amount, "");
  }
  assert.equal(contractPreview([{ quantity: "1,000", unitPrice: "1,234.56" }]).amount, "1,234,560.00");
});

test("a catalog lookup only fills empty specification fields", async t => {
  const { oe, change, enter, requests } = productForm(t);
  enter(oe, "custom");
  const pending = change("K1");
  requests[0](50);
  await pending;
  assert.equal(oe.value, "custom");
});

test("the last model wins even when the original response arrives last", async t => {
  const { code, price, oe, change, blur, requests, totals } = productForm(t);
  const first = change("K8053LA");
  await blur();
  const second = change("K8053LB");
  assert.equal(requests.length, 2);
  requests[1](58);
  await second;
  requests[0](80);
  await first;
  assert.deepEqual([code.value, oe.value, price.value], ["K8053LB", "OE-K8053LB", "58"]);
  assert.deepEqual(totals, ["58"]);
});

test("changing a model clears its automatic price immediately and never discards a manual price", async t => {
  const { code, price, oe, change, enter, requests, totals } = productForm(t);
  const first = change("K8053LA");
  requests[0](80);
  await first;
  const second = change("K8053LB");
  assert.deepEqual([price.value, oe.value], ["", ""]);
  requests[1](0);
  await second;
  assert.deepEqual(totals, ["80", "", "0"]);
  enter(price, "12.34");
  await change("K8053LA"); // cached result
  assert.deepEqual([code.value, price.value], ["K8053LA", "12.34"]);
  const pending = change("K8053LC");
  enter(code, "");
  requests[2](40);
  await pending;
  assert.deepEqual([code.value, oe.value, price.value], ["", "", "12.34"]);
});

test("price typed during lookup, source quote rows and purchase prices stay under user control", async t => {
  const { code, price, oe, change, enter, requests, blur } = productForm(t);
  const pending = change("K8053LA");
  enter(price, "45");
  enter(oe, "manual-oe");
  requests[0](80);
  await pending;
  assert.equal(price.value, "45");
  assert.equal(oe.value, "manual-oe");
  code.readOnly = price.readOnly = true;
  code.value = "K8053LB";
  await blur();
  assert.equal(requests.length, 1);
  assert.equal(price.value, "45");

  const purchase = productForm(t, { sales: false });
  const lookup = purchase.change("K8053LA");
  purchase.requests[0](80);
  await lookup;
  assert.equal(purchase.price.value, "");
});

for (const sales of [false, true]) {
  test(`multiline catalog OE numbers stay separate on ${sales ? "sales" : "purchase"} model changes`, async t => {
    const { change, requests, price, oe, enter } = productForm(t, { sales });
    const left = change("K7432L");
    requests[0](2, "ABC123\r\nDEF456");
    await left;
    assert.equal(oe.value, "ABC123 / DEF456");
    const right = change("K7432R");
    assert.equal(oe.value, "");
    requests[1](32, "OTHER123");
    await right;
    assert.deepEqual([oe.value, price.value], ["OTHER123", sales ? "32" : ""]);
    enter(oe, "CUSTOM-1");
    await change("K7432L");
    assert.equal(oe.value, "CUSTOM-1");
  });
}

test("sales PDF failure preserves quantities, dates and terms for resubmission", async t => {
  const original = globalThis.FormData;
  const values = [["quantity[]", "100"], ["delivery_date[]", "分批发货"], ["quality_terms", "样品验收"]];
  const form = { action: "/sales-contracts/generate", values: structuredClone(values) };
  globalThis.FormData = class extends URLSearchParams {
    constructor(source) { super(source.values); }
  };
  t.after(() => { globalThis.FormData = original; });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, form.action);
    assert.deepEqual([...options.body], values);
    return new Response(JSON.stringify({ error: "生成失败，请核对" }), { status: 400 });
  });
  await assert.rejects(downloadSalesContract(form), /生成失败，请核对/);
  assert.deepEqual(form.values, values);
});
