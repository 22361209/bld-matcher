import assert from "node:assert/strict";
import test from "node:test";
import {createMigrationReview} from "../../static/pages/costing_migration_review.js";
import {createCostPreviewGate, editableCostPayload} from "../../static/pages/costing_edit.js";
import {createWeightLookup} from "../../static/pages/costing_weight_lookup.js";

function setup(checkCredit = true) {
  const button = () => ({addEventListener(name, fn) { this[name] = fn; }});
  const confirm = button(), defer = button(), locate = button();
  const credit = {
    value: "", scrollIntoView() {}, focus() { this.focused = true; }, select() { this.selected = true; },
  };
  const summary = {focus() { this.focused = true; }};
  const fields = {
    "[data-costing-approve]": confirm, "[data-costing-defer]": defer,
    "[data-costing-review-credit]": checkCredit ? locate : null, summary,
  };
  const panel = {open: true, querySelector: key => fields[key]};
  const review = createMigrationReview({
    elements: {namedItem: name => name === "scrap_credit_override" ? credit : null},
    querySelector: key => key === "[data-migration-review]" ? panel : null,
  });
  return {review, panel, summary, credit, confirm, defer, locate};
}

test("only the explicit confirm button sends an intent and no reviewer text or amounts", () => {
  const {review, confirm, defer} = setup(false);
  const save = {dataset: {costingSave: ""}}, leave = {dataset: {costingLeaveSave: ""}};
  for (const ready of [false, true]) {
    if (ready) review.displayed("current");
    for (const submitter of [null, undefined, save, leave, defer]) {
      assert.equal(review.submission(submitter, "current"), null);
    }
  }
  assert.deepEqual(review.submission(confirm, "current"), {confirmed: true});
  const payload = editableCostPayload({migration: {pending: true}, migration_review: {confirmed: true},
    items: [{id: "b".repeat(32), review_note: ""}], suggested_tax_price_override: "123.456"});
  assert.equal(payload.suggested_tax_price_override, "123.456");
  assert.equal("migration" in payload || "migration_review" in payload, false);
});

test("missing disputed credit focuses the actual input and explicit zero is valid", () => {
  const {review, confirm, credit, locate} = setup();
  assert.throws(() => review.submission(confirm, ""), /实际抵减额/);
  assert.ok(credit.focused && credit.selected);
  credit.focused = false;
  locate.click();
  assert.ok(credit.focused);
  credit.value = "0";
  review.displayed("0");
  assert.deepEqual(review.submission(confirm, "0"), {confirmed: true});
});

test("deferring keeps the draft intact without submitting or unlocking it", () => {
  const {panel, summary, credit, defer, review} = setup();
  credit.value = "1.22";
  defer.click();
  assert.equal(panel.open, false);
  assert.ok(summary.focused);
  assert.equal(credit.value, "1.22");
  assert.equal(review.submission(defer, credit.value), null);
});

function delayedWeights(...codes) {
  const {review, confirm} = setup(false);
  const items = codes.map(product_code => ({
    product_code, mode: "weight", category: "焊接组件", weight: "1.57", unit_price: "10",
    weight_source: {kind: "stamping", source_id: product_code},
  }));
  const snapshot = () => JSON.stringify(editableCostPayload({version: 2, items}));
  const requests = new Map();
  const weights = createWeightLookup({
    items, notify: () => review.invalidate(),
    lookup: code => new Promise(resolve => requests.set(code, resolve)),
  });
  const finish = code => requests.get(code)({candidates: [
    {kind: "stamping", source_id: code, gross_weight: "3.14", token: code + "-new"},
  ]});
  review.displayed(snapshot());
  return {items, review, confirm, weights, requests, finish, snapshot, click: () => review.submission(confirm, snapshot())};
}

test("a click during a multi-row refresh cannot confirm late weights or survive until the new preview", async () => {
  const {items, weights, review, confirm, finish, snapshot, click} = delayedWeights("A", "B");
  assert.equal(confirm.disabled, false);
  const pending = weights.refreshStamps();
  assert.equal(confirm.disabled, true);
  assert.throws(click, /复算/);
  finish("B");
  await weights.resolve(items[1]);
  assert.deepEqual(items.map(row => row.weight), ["1.57", "3.14"]);
  assert.equal(weights.unresolved(), items[0]);
  assert.throws(click, /复算/);
  finish("A");
  await pending;
  assert.equal(weights.unresolved(), undefined);
  assert.equal(items[0].weight, "3.14");
  assert.equal(confirm.disabled, true);
  assert.throws(click, /复算/);
  review.displayed(snapshot());
  assert.equal(confirm.disabled, false);
  assert.deepEqual(click(), {confirmed: true});
});

test("a failed refresh blocks confirmation even when the old input is unchanged", async () => {
  const {weights, requests, items, snapshot, click} = delayedWeights("A");
  const before = snapshot();
  const pending = weights.refreshStamps();
  requests.get("A")({ok: false, error: "取重失败"});
  await pending;
  assert.equal(weights.unresolved(), items[0]);
  assert.equal(snapshot(), before);
  assert.throws(click, /复算/);
});

test("only a successful preview of the current inputs permits confirmation", () => {
  const {review, confirm} = setup(false);
  const gate = createCostPreviewGate();
  const click = () => review.submission(confirm, "current");
  assert.throws(click, /复算/);
  const old = gate.current();
  review.displayed("previous");
  assert.throws(click, /复算/);
  gate.invalidate();
  review.invalidate();
  if (gate.accepts(old)) review.displayed("previous");
  assert.throws(() => review.submission(confirm, "previous"), /复算/);
  review.displayed("current");
  assert.deepEqual(click(), {confirmed: true});
});
