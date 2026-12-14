import assert from "node:assert/strict";
import test from "node:test";
import {createMigrationReview} from "../../static/pages/costing_migration_review.js";
import {editableCostPayload} from "../../static/pages/costing_edit.js";

const submit = {hasAttribute: key => key === "data-costing-approve"};
const save = {hasAttribute: () => false};
const field = (value = "") => ({value, focus() { this.focused = true; }});

function setup() {
  const line = {...field(), dataset: {reviewLine: "b".repeat(32)}, getAttribute: () => "第 2 项处理说明"};
  const fields = {"[data-review-basis]": field(), "[data-review-net]": field(), "[data-review-scrap]": field()};
  const amounts = ["scrap_credit", "net_cost"].map(reviewAmount => ({dataset: {reviewAmount}}));
  const panel = {
    querySelector: key => fields[key],
    querySelectorAll: key => ({
      "input, textarea": [line, ...Object.values(fields)], "[data-review-line]": [line], "[data-review-amount]": amounts,
    })[key],
  };
  const review = createMigrationReview({querySelector: () => panel});
  return {review, panel, line, amounts, basis: fields["[data-review-basis]"], net: fields["[data-review-net]"],
    scrap: fields["[data-review-scrap]"]};
}

test("migration evidence is only sent by the explicit approval action and is associated by original row ID", () => {
  const {review, line, basis, net, scrap} = setup();
  assert.equal(review.hasInput(), false);
  line.value = "原辅助编码为规格";
  basis.value = "核对原始单据及当前物料清单";
  net.value = " 11/3 ";
  scrap.value = "0";
  assert.equal(review.hasInput(), true);
  assert.equal(review.submission(save), null);
  assert.equal(review.submission(null), null);
  const evidence = review.submission(submit);
  assert.deepEqual(evidence, {basis: basis.value, net: "11/3", scrap_credit: "0", rows: {[line.dataset.reviewLine]: line.value}});
  const payload = editableCostPayload({migration: {pending: true}, migration_review: evidence,
    items: [{id: line.dataset.reviewLine, review_note: ""}], suggested_tax_price_override: "123.456"});
  assert.equal(payload.suggested_tax_price_override, "123.456");
  assert.equal("migration" in payload || "migration_review" in payload, false);
});

test("an empty approval, whitespace and missing reconciliation amounts do not trigger approval", () => {
  const {review, panel, line, basis, net, scrap} = setup();
  assert.throws(() => review.submission(submit), /第 2 项处理说明/);
  assert.ok(panel.open && line.focused);
  line.value = "核   对";
  assert.throws(() => review.submission(submit), /处理说明/);
  line.value = "原辅助编码为规格";
  basis.value = "已经    核对";
  assert.throws(() => review.submission(submit), /整单核对依据/);
  basis.value = "核对原始单据及当前物料清单";
  assert.throws(() => review.submission(submit), /抵减额/);
  scrap.value = "0";
  assert.throws(() => review.submission(submit), /抵减后成本/);
  net.value = "0";
  assert.equal(review.submission(submit).net, "0");
});

test("unrounded reconciliation values never autofill reviewer input and clear on a stale preview", () => {
  const {review, amounts, net, scrap} = setup();
  review.showAmounts({net_cost: "3.666666666666666667", net_cost_fraction: "11/3", scrap_credit: "0"});
  assert.deepEqual(amounts.map(node => node.textContent), ["0", "11/3"]);
  assert.equal(review.hasInput(), false);
  net.value = "3.666666666666666667";
  scrap.value = "0";
  review.showAmounts(null);
  assert.deepEqual(amounts.map(node => node.textContent), ["—", "—"]);
  assert.equal(net.value, "3.666666666666666667");
  assert.equal(scrap.value, "0");
});
