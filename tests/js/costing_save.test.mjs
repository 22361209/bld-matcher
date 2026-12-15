import assert from "node:assert/strict";
import test from "node:test";
import {calculationIssues, createCostPreviewGate, editableCostPayload} from "../../static/pages/costing_edit.js";
import {createWeightLookup} from "../../static/pages/costing_weight_lookup.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";
import {createScrapSummary} from "../../static/pages/costing_scrap.js";

function delayedWeights(...codes) {
  const items = codes.map(product_code => ({
    product_code, mode: "weight", category: "焊接组件", weight: "1.57", unit_price: "10",
    weight_source: {kind: "stamping", source_id: product_code, product_code},
  }));
  const payload = () => editableCostPayload({version: 2, items});
  const buttons = Array.from({length: 3}, () => new EventTarget()); // Header, summary, save-and-return.
  const gate = createCostPreviewGate(buttons);
  const requests = new Map();
  const weights = createWeightLookup({
    items, notify: () => gate.invalidate(),
    lookup: code => new Promise(resolve => requests.set(code, resolve)),
  });
  const finish = code => requests.get(code)({candidates: [
    {kind: "stamping", source_id: code, product_code: code, gross_weight: "3.14", token: code + "-new"},
  ]});
  const preview = () => gate.displayed(gate.current(), gate.key(payload()));
  const expectEnabled = expected => {
    buttons.forEach(button => assert.equal(button.disabled, !expected));
    assert.equal(gate.canSave(payload()), expected);
  };
  preview();
  return {items, gate, buttons, weights, requests, finish, payload, preview, expectEnabled};
}

function pointer(button, type, pointerId = 1, pointerType = "mouse") {
  return button.dispatchEvent(Object.assign(new Event(type, {cancelable: true}), {pointerId, pointerType, detail: 1}));
}

test("releasing a press begun during reweighing or preview never saves the newly displayed price", async () => {
  for (const index of [0, 1, 2]) {
    const {buttons, weights, finish, preview, expectEnabled} = delayedWeights("A");
    const button = buttons[index];
    let requests = 0;
    // Like the dialog, this listener submits even if the browser's default action was prevented.
    button.addEventListener("click", () => { requests++; });
    const pending = weights.refreshStamps();
    if (index === 0) pointer(button, "pointerdown");
    finish("A");
    await pending;
    expectEnabled(false);
    if (index !== 0) pointer(button, "pointerdown");
    preview();
    expectEnabled(true);
    assert.equal(pointer(button, "click"), false);
    assert.equal(requests, 0);
    pointer(button, "pointerdown");
    assert.equal(pointer(button, "click"), true);
    assert.equal(requests, 1);
  }
});

test("a press cannot span preview generations even at the same price or survive cancellation", () => {
  const {buttons: [button], gate, preview} = delayedWeights("A");
  pointer(button, "pointerdown");
  gate.invalidate();
  preview();
  assert.equal(pointer(button, "click"), false);
  pointer(button, "pointerdown");
  pointer(button, "pointercancel");
  assert.equal(pointer(button, "click"), false);
  pointer(button, "pointerdown", 2, "touch");
  assert.equal(pointer(button, "click", 3, "touch"), false);
  pointer(button, "pointerdown", 4, "touch");
  assert.equal(pointer(button, "click", 4, "touch"), true);
  const keyboard = Object.assign(new Event("click", {cancelable: true}), {detail: 0, pointerType: ""});
  assert.equal(button.dispatchEvent(keyboard), true);
});

test("all save actions wait for the displayed result of the last lookup, not just the first row", async () => {
  const {items, weights, finish, preview, expectEnabled} = delayedWeights("A", "B");
  expectEnabled(true);
  const pending = weights.refreshStamps();
  expectEnabled(false);
  finish("B");
  await weights.resolve(items[1]);
  assert.deepEqual(items.map(row => row.weight), ["1.57", "3.14"]);
  assert.equal(weights.unresolved(), items[0]);
  expectEnabled(false);
  finish("A");
  await pending;
  assert.equal(weights.unresolved(), undefined);
  assert.equal(items[0].weight, "3.14");
  expectEnabled(false);
  preview();
  expectEnabled(true);
});

test("a failed refresh blocks saving unchanged inputs, a successful retry still needs a preview", async () => {
  const {weights, requests, items, payload, expectEnabled, finish, preview} = delayedWeights("A");
  const before = payload();
  const pending = weights.refreshStamps();
  requests.get("A")({ok: false, error: "取重失败"});
  await pending;
  assert.equal(weights.unresolved(), items[0]);
  assert.deepEqual(payload(), before);
  expectEnabled(false);
  const retry = weights.refreshStamps();
  finish("A");
  await retry;
  expectEnabled(false);
  preview();
  expectEnabled(true);
});

test("a late lookup cannot overwrite a subsequent manual weight, or unlock an outdated preview", async () => {
  const {items, gate, weights, payload, finish, expectEnabled, preview} = delayedWeights("A");
  const old = gate.current(), oldKey = gate.key(payload());
  const pending = weights.refreshStamps();
  items[0].weight = "8.7";
  weights.manual(items[0]);
  gate.displayed(old, oldKey);
  expectEnabled(false);
  preview();
  finish("A");
  await pending;
  assert.equal(items[0].weight, "8.7");
  expectEnabled(true);
});

test("save binds to exact input, source and order but does not wait for an unrelated remark", () => {
  const {payload, gate, expectEnabled, preview} = delayedWeights("A", "B");
  const body = payload();
  assert.ok(gate.canSave({...body, remark: "备注", items: body.items.map(row => ({...row, remark: "行备注"}))}));
  for (const change of [{version: 3}, {scrap_credit_override: "0"}, {suggested_tax_price_override: "150"},
    {items: [...body.items].reverse()}, {items: [{...body.items[0], unit_price: "10.00000001"}, body.items[1]]},
    {items: [{...body.items[0], weight_choice: "replacement"}, body.items[1]]}]) {
    assert.equal(gate.canSave({...body, ...change}), false);
  }
  const old = gate.current();
  gate.invalidate();
  gate.displayed(old, gate.key(body));
  expectEnabled(false);
  preview();
  expectEnabled(true);
});

test("draft credit field distinguishes missing input from explicit zero and retains the suggested input", () => {
  const actual = {value: ""};
  const nodes = new Map();
  const form = {
    querySelector(key) {
      if (!nodes.has(key)) nodes.set(key, {replaceChildren() {}});
      return nodes.get(key);
    },
    elements: {namedItem: key => key === "scrap_credit_override" ? actual : null},
  };
  const summary = createScrapSummary(form, String);
  const note = () => form.querySelector("[data-scrap-applied]").textContent;
  const sheet = {id: "original", items: [], credit_required: true, scrap_complete: false, scrap_known_amount: "1", suggested_tax_price_override: "150", suggested_tax_price: null};
  summary.update(sheet);
  assert.equal(note(), "");
  assert.equal(actual.value, "");
  for (const amount of ["0", "2"]) {
    actual.value = amount;
    summary.update({...sheet, scrap_credit: amount});
    assert.equal(note(), `手动采用 ${amount} 元/件。`);
    assert.doesNotMatch(form.querySelector("[data-scrap-complete]").textContent, /待补/);
    const saved = editableCostPayload(sheet, {scrap_credit_override: amount});
    assert.equal(saved.scrap_credit_override, amount);
    assert.equal(saved.suggested_tax_price_override, "150");
    assert.equal("credit_required" in saved, false);
  }
});

test("the copy preview and new sheet retain a required credit without weakening an existing sheet", () => {
  const draft = {items: [], credit_required: true};
  assert.equal(editableCostPayload(draft).credit_required, true);
  assert.equal(editableCostPayload(draft, {scrap_credit_override: "0"}).credit_required, true);
  assert.ok(!("credit_required" in editableCostPayload({...draft, id: "saved"})));
  assert.ok(!("credit_required" in editableCostPayload({...draft, credit_required: false})));
});

test("a row note preceding a scrap warning is counted once and a resolved warning stays cleared", () => {
  const item = {review_note: "查明来源", scrap_issue: "冲压件缺净重，废料待核算"};
  assert.deepEqual(calculationIssues({items: [{...item, issues: [item.review_note, item.scrap_issue]}]}).rows,
    [[item.scrap_issue]]);
  for (const amount of ["0", "2"]) {
    assert.deepEqual(calculationIssues({items: [{...item, issues: [item.review_note]}],
      scrap_credit_override: amount, issues: []}).rows, [[]]);
  }
});

test("only an existing empty category may stay empty in a draft, arbitrary input is still rejected", () => {
  const row = {id: "saved", category: "", mode: "fixed", review_note: "查明来源"};
  const categories = createLineCategories({category_aliases: {衬套组件: []}}, [row, {category: ""}]);
  const field = {dataset: {itemIndex: "0"}, value: "", removeAttribute() {}, setAttribute() {}};
  assert.equal(categories.commit(field), true);
  const body = editableCostPayload({id: "sheet", items: [row]}, {}, categories);
  assert.equal(body.items[0].id, "saved");
  assert.equal(body.items[0].review_note, "查明来源");
  assert.equal("category" in body.items[0], false);
  assert.equal(categories.commit({...field, dataset: {itemIndex: "1"}}), false);
  assert.equal(categories.commit({...field, value: "1234"}), false);
  assert.equal(categories.commit({...field, value: "衬"}), true);
  assert.equal(row.category, "衬套组件");
});

test("the editor schema comes from the rendered page, never the editable data", () => {
  for (const row of [{}, {id: "existing", version: 1}]) {
    const record = {...row, items: [], editor_schema: "saved"};
    const values = {editor_schema: "typed"};
    assert.equal(editableCostPayload(record, values).editor_schema, undefined);
    assert.equal(editableCostPayload(record, values, undefined, "current").editor_schema, "current");
  }
});
