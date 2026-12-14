import assert from "node:assert/strict";
import test from "node:test";
import {createWeightLookup} from "../../static/pages/costing_weight_lookup.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";
import {changeCostMode} from "../../static/pages/costing_part_picker.js";
import {setManualUnitPrice} from "../../static/pages/costing_line_pricing.js";
import {editableCostPayload} from "../../static/pages/costing_edit.js";

const sheet = (category, name) => ({name, category, mode: "weight", product_code: "P1", weight: "1"});
const part = {kind: "stamping", source_id: "P", product_code: "P1", gross_weight: "2", token: "plate"};

test("only an explicit charge selection detaches a disabled manufacturing category", async () => {
  const item = {...sheet("支架用材", "主板"), id: "saved", weight_source: part, weight: "2", scrap_expected: true};
  const items = [item];
  const categories = createLineCategories({
    saved_category_groups: {saved: "焊接组件"}, category_disabled_terms: ["支架用材"],
    category_groups: {电泳: "本体表面处理"}, category_aliases: {电泳: []}, category_keys: {电泳: "本体表面处理"},
  }, items);
  const weights = createWeightLookup({items, categoryGroup: categories.itemGroup, notify() {}});
  assert.equal(weights.canLookup(item), true);
  const fresh = sheet("焊接组件", "主板");
  items.push(fresh);
  assert.equal(weights.canLookup(fresh), false);
  categories.input(item, "");
  const pending = structuredClone(item);
  await weights.refreshStamps();
  assert.deepEqual(item, pending);
  for (const [value, eligible] of [["支架用材", true], ["电泳", false]]) {
    categories.input(item, value);
    assert.ok(categories.commit({dataset: {itemIndex: "0"}, value, removeAttribute() {}}));
    weights.reclassify(item);
    assert.equal(weights.canLookup(item), eligible);
    assert.equal(item.weight_source, eligible ? part : undefined);
    assert.equal(item.scrap_expected, eligible);
  }
});

test("refreshing metal weights never replaces a charge that shares a part code", async () => {
  const fees = [
    sheet("本体表面处理", "电泳费"), sheet("运送", "外地"), sheet("内包装", "材料"),
    sheet("球头组件", "镀锌费"), sheet("衬套组件", "喷塑费"), sheet("焊接组件", "冲压制造费"),
    sheet("球头组件", "热处理费"), sheet("衬套组件", "硫化费用"), sheet("焊接组件", "冲压费"),
    sheet("成品运费", "短途"),
  ];
  const before = structuredClone(fees);
  const material = {...sheet("衬套组件", "冲压支架"), scrap_expected: true};
  let calls = 0;
  const lookup = createWeightLookup({
    items: [material, ...fees], notify() {},
    categoryGroup: item => item.category === "运送" ? "成品运费" : item.category,
    lookup: async () => { calls++; return {candidates: [part]}; },
  });
  await lookup.refreshStamps();
  assert.equal(calls, 1);
  assert.deepEqual(fees, before);
  assert.equal(material.weight, "2");
  assert.equal(material.scrap_expected, true);
  assert.equal(await lookup.settle(), undefined);
});

test("a fee entered during a pending refresh keeps the current weight", async () => {
  const item = sheet("焊接组件", "主板");
  let complete;
  const lookup = createWeightLookup({items: [item], notify() {},
    lookup: () => new Promise(resolve => { complete = resolve; })});
  const waiting = lookup.resolve(item, true);
  item.category = "本体表面处理";
  item.name = "电泳";
  complete({candidates: [part]});
  await waiting;
  assert.equal(item.weight, "1");
  assert.equal(item.weight_source, undefined);
  assert.equal(await lookup.settle(), undefined);
});

test("a stamping lookup fills only blank prices including an explicitly configured zero", () => {
  const items = [];
  const lookup = createWeightLookup({items, notify() {}});
  for (const [old, price, expected] of [["", "4.3001", "4.3001"], [null, "0", "0"], ["0", "4", "0"],
    ["3", "5", "3"], ["", null, ""]]) {
    const item = {...sheet("焊接组件", "主板"), unit_price: old};
    items.push(item);
    lookup.choose(item, {...part, unit_price: price});
    assert.equal(item.unit_price, expected);
  }
  const tube = sheet("焊接组件", "焊接管");
  items.push(tube);
  lookup.choose(tube, {...part, kind: "tube", unit_price: "8"});
  assert.equal(tube.unit_price, undefined);
});

test("manual lookup and a stale candidate cannot turn a fee into a stamped part", async () => {
  const item = sheet("本体表面处理", "电泳");
  let calls = 0;
  const lookup = createWeightLookup({items: [item], notify() {}, lookup: async () => {
    calls++;
    return {candidates: [part, {...part, token: "second"}]};
  }});
  await lookup.resolve(item, true);
  assert.equal(calls, 0);
  item.category = "焊接组件";
  item.name = "主板";
  await lookup.resolve(item, true);
  assert.equal(lookup.state(item).phase, "multiple");
  item.category = "成品运费";
  lookup.choose(item, {...part, unit_price: "9"});
  assert.equal(await lookup.settle(), undefined);
  assert.equal(item.weight, "1");
  assert.equal(item.weight_source, undefined);
  assert.equal(item.unit_price, undefined);
  assert.equal(item.scrap_expected, false);
  assert.equal(calls, 1);
});

test("switching to estimate cancels a pending lookup and retains the typed values", async () => {
  const item = {...sheet("焊接组件", "主板"), unit_price: "3"};
  let complete;
  const lookup = createWeightLookup({items: [item], notify() {},
    lookup: () => new Promise(resolve => { complete = resolve; })});
  const pending = lookup.resolve(item, true);
  item.mode = "estimate";
  lookup.clearMode(item);
  complete({candidates: [part]});
  await pending;
  lookup.choose(item, part);
  assert.equal(item.weight, "1");
  assert.equal(item.unit_price, "3");
  assert.equal(item.weight_source, undefined);
  assert.equal(item.scrap_expected, false);
  assert.equal(await lookup.settle(), undefined);
});

test("moving a material to freight detaches the weight without editing a separate manual fee", () => {
  const material = {...sheet("焊接组件", "主板"), weight_source: part, weight: "2", scrap_expected: true};
  const fee = sheet("成品运费", "短途");
  const before = structuredClone(fee);
  const lookup = createWeightLookup({items: [material, fee], notify() {},
    categoryGroup: item => item.category === "客户短途" ? "成品运费" : item.category});
  lookup.reclassify(fee);
  assert.deepEqual(fee, before);
  material.category = "客户短途";
  lookup.reclassify(material);
  assert.equal(material.weight, "2");
  assert.equal(material.weight_source, undefined);
  assert.equal(material.weight_choice, null);
  assert.equal(material.scrap_expected, false);
  assert.equal(lookup.canLookup(material), false);
  material.category = "焊接组件";
  lookup.reclassify(material);
  assert.equal(lookup.canLookup(material), true);
  assert.equal(material.weight_source, undefined);
  assert.equal(material.scrap_expected, true);
  assert.equal(material.grade_source.source_id, part.source_id);
});

test("only the confirmed row retains scrap review after returning from a charge, even while estimated", () => {
  for (const phase of ["active", "estimate", "retyping"]) {
    const material = sheet("焊接组件", "主板");
    const manual = sheet("焊接组件", "主板");
    const items = [material, manual];
    const weights = createWeightLookup({items, notify() {}});
    weights.choose(material, {...part, unit_price: "5"});
    for (const item of items) {
      if (phase !== "active") {
        changeCostMode(item, "estimate");
        weights.clearMode(item);
        item.amount = "8";
      }
      if (phase === "retyping") {
        item.product_code = "";
        weights.changed(item);
      }
      item.category = "本体表面处理";
      weights.reclassify(item);
      assert.ok(!item.scrap_expected && !item.estimate_scrap_expected && !item.grade_source);
      item.category = "焊接组件";
      weights.reclassify(item);
      if (phase === "retyping") {
        item.product_code = part.product_code;
        weights.changed(item);
      }
      if (phase !== "active") {
        const [row] = editableCostPayload({items: [item]}).items;
        assert.ok(!row.scrap_expected);
        assert.equal(row.estimate_scrap_expected, item === material);
        assert.equal(row.amount, "8");
        changeCostMode(item, "weight");
      }
      assert.ok(!item.weight_source && !item.weight_choice);
      item.weight = "2"; // Even an identical manual weight isn't a scrap measurement.
      weights.manual(item);
      setManualUnitPrice(item, "6");
    }
    const [stamp, fee] = editableCostPayload({items}).items;
    assert.equal(stamp.grade_choice, part.token);
    assert.equal(stamp.weight_choice, null);
    assert.equal(stamp.scrap_expected, true);
    assert.equal(stamp.unit_price, "6");
    assert.ok(!fee.grade_choice && !fee.scrap_expected);
    assert.equal(fee.weight_choice, null);
  }
});

test("trial mode accepts a manual weight without lookup controls or a pending request", async () => {
  const item = {...sheet("焊接组件", "主板"), scrap_expected: true};
  let attempts = 0;
  const weights = createWeightLookup({items: [item], available: false, notify() {}, lookup() {attempts++;}});
  weights.changed(item);
  assert.equal(weights.canLookup(item), false);
  await weights.resolve(item, true);
  await weights.refreshStamps();
  assert.equal(await weights.settle(), undefined);
  assert.equal(attempts, 0);
  item.weight = "0.55";
  weights.manual(item);
  assert.equal(item.weight, "0.55");
  assert.equal(weights.unresolved(), undefined);
});

test("a newly inserted template can keep a pending scrap check without inventing a source", () => {
  const items = [];
  const weights = createWeightLookup({items, notify() {}, available: false});
  for (const change of ["category", "mode"]) {
    const item = {...sheet("焊接组件", "主板"), scrap_expected: true};
    items.push(item);
    if (change === "category") {
      item.category = "成品运费";
      weights.reclassify(item);
      item.category = "焊接组件";
      weights.reclassify(item);
    } else {
      changeCostMode(item, "fixed");
      weights.clearMode(item);
      changeCostMode(item, "weight");
      weights.changed(item, false);
    }
    assert.equal(item.scrap_expected, true);
    assert.ok(!item.weight_source && !item.grade_source && !item.weight_choice && !item.grade_choice);
  }
});

test("a category entered last exposes the lookup without starting it or overwriting a manual row", async () => {
  const items = [], changes = [];
  const weights = createWeightLookup({items, notify: item => changes.push(weights.canLookup(item)),
    lookup: async () => {throw Error("Unexpected lookup");}});
  const item = sheet("", "主板");
  items.push(item);
  weights.changed(item);
  item.category = "球头组件";
  weights.reclassify(item);
  item.category = "本体表面处理";
  weights.reclassify(item);
  assert.deepEqual(changes, [false, true, false]);
  assert.equal(item.weight, "1");
  assert.equal(weights.state(item), undefined);
});

test("the costing editor only requests stamping weights and leaves tube prices in the tube catalogue", async () => {
  const tube = {...sheet("衬套组件", "内管"), mode: "unit", cost_source: {kind: "tube"}};
  const stamp = sheet("焊接组件", "冲压件");
  const calls = [];
  const controller = createWeightLookup({items: [tube, stamp], notify() {},
    lookup: async (_code, kind) => { calls.push(kind); return {candidates: [part]}; }});
  controller.changed(tube);
  await controller.resolve(tube, true);
  assert.equal(controller.canLookup(tube), false);
  assert.equal(tube.weight, "1");
  await controller.resolve(stamp, true);
  assert.deepEqual(calls, ["stamping"]);
  assert.equal(stamp.weight, "2");
});

test("cost refresh leaves same-code welding, finishing and unconfirmed processes untouched", async () => {
  const items = ["焊接物料", "焊 丝", "焊接辅料", "磷化", "发黑", "达克罗", "镀镍", "特殊工序"].map(
    name => ({...sheet("衬套组件", name), unit_price: "12"}));
  const before = structuredClone(items);
  let calls = 0;
  const weights = createWeightLookup({items, notify() {}, lookup: async () => {
    calls++;
    return {candidates: [{...part, name: "主板", unit_price: "5.123"}]};
  }});
  await weights.refreshStamps();
  assert.equal(calls, 0);
  assert.deepEqual(items, before);
  assert.equal(weights.unresolved(), undefined);
  const unknown = items.at(-1);
  weights.changed(unknown);
  assert.equal(await weights.settle(), undefined);
  assert.equal(calls, 0);
  assert.equal(unknown.weight, "1");
  await weights.resolve(unknown, true);
  assert.equal(calls, 1);
  assert.equal(unknown.weight, "2");
  assert.equal(unknown.unit_price, "12");
});

test("cancelling a change restores the automatic price and a missing grade cannot reuse it", async () => {
  const item = sheet("焊接组件", "主板");
  const weights = createWeightLookup({items: [item], notify() {}});
  weights.choose(item, {...part, unit_price: "5.123"});
  const restore = weights.checkpoint(item);
  item.product_code = "P2";
  weights.changed(item);
  assert.equal(item.unit_price, "");
  item.product_code = "P1";
  restore();
  assert.equal(item.unit_price, "5.123");
  assert.equal(item.auto_grade_price, true);
  weights.choose(item, {...part, source_id: "different", unit_price: null});
  assert.equal(item.unit_price, "");
  assert.equal(item.auto_grade_price, undefined);
  weights.choose(item, {...part, unit_price: "0"});
  item.name = "焊接物料";
  weights.reclassify(item);
  assert.equal(item.unit_price, "0");
  assert.equal(item.auto_grade_price, true);
  assert.equal(item.scrap_expected, true);
  item.category = "本体表面处理";
  weights.reclassify(item);
  assert.equal(item.unit_price, "");
  assert.equal(item.auto_grade_price, undefined);
  assert.equal(item.scrap_expected, false);
});

test("a fee restored from an estimate drops the parked steel rate but retains a typed zero", async () => {
  for (const manual of [true, false]) {
    const item = sheet("焊接组件", "主板");
    if (manual) item.unit_price = "0";
    const items = [item];
    const weights = createWeightLookup({items, notify() {}});
    weights.choose(item, {...part, unit_price: "5"});
    changeCostMode(item, "estimate");
    weights.clearMode(item);
    item.name = "电泳";
    item.category = "本体表面处理";
    weights.reclassify(item);
    changeCostMode(item, "weight");
    weights.changed(item, false);
    await weights.settle();
    const [line] = editableCostPayload({items}).items;
    assert.equal(line.unit_price, manual ? "0" : "");
    assert.equal(line.auto_grade_price, undefined);
    assert.equal(line.scrap_expected, false);
    assert.equal(line.weight_choice, null);
  }
});

test("a manual weight keeps its chosen steel identity until a code change", async () => {
  const item = sheet("焊接组件", "主板");
  const items = [item];
  const weights = createWeightLookup({items, notify() {},
    lookup: async () => ({candidates: [{...part, source_id: "new-spec", unit_price: "9"}]})});
  weights.choose(item, {...part, unit_price: "5"});
  item.weight = "0.2";
  weights.manual(item);
  const [submitted] = editableCostPayload({items}).items;
  assert.equal(submitted.grade_choice, part.token);
  assert.equal(submitted.weight_choice, null);
  await weights.refreshStamps();
  assert.equal(weights.state(item).phase, "multiple");
  assert.equal(item.weight, "0.2");
  assert.equal(item.unit_price, "5");
  assert.equal(item.grade_source.source_id, part.source_id);
  const restore = weights.checkpoint(item);
  item.product_code = "P2";
  weights.changed(item);
  assert.ok(!item.grade_choice && !item.grade_source);
  assert.equal(item.unit_price, "");
  item.product_code = "P1";
  restore();
  assert.equal(item.grade_choice, part.token);
  assert.equal(item.grade_source.source_id, part.source_id);
});

test("a name cannot trigger stamping or change a chosen material, price or weight", async () => {
  const items = ["主板", "焊接管", "主板酸洗", "主板焊接材料", "主板 焊接辅材", "主板装箱"].map(
    name => sheet("衬套组件", name));
  const before = structuredClone(items);
  let calls = 0;
  const controller = createWeightLookup({items, notify() {},
    lookup: async () => {calls++; return {candidates: [{...part, unit_price: "4"}]};}});
  for (const item of items) {
    assert.equal(controller.canLookup(item), true);
    controller.changed(item);
  }
  await controller.refreshStamps();
  await controller.settle();
  assert.equal(calls, 0);
  assert.deepEqual(items, before);
  for (const item of items) {
    await controller.resolve(item, true);
    const saved = structuredClone(item);
    item.name = "电泳";
    controller.reclassify(item);
    assert.deepEqual(item, {...saved, name: "电泳"});
    assert.equal(item.unit_price, "4");
    assert.equal(item.weight, "2");
    assert.equal(item.scrap_expected, true);
  }
});

test("a fresh grade selection is explicit even if the previous saved rate and material match", () => {
  const original = {...part, unit_price: "5"};
  const other = {...part, source_id: "other", product_code: "P2", unit_price: "7", token: "other-rate"};
  const item = {...sheet("焊接组件", "主板"), weight_source: original, auto_grade_price: true, unit_price: "5"};
  const lookup = createWeightLookup({items: [item], notify() {}});
  const payload = () => editableCostPayload({items: [item]}).items[0];
  lookup.choose(item, {...original, unit_price: "9"});
  assert.equal(payload().unit_price, "5");
  assert.ok(!payload().grade_price_action);
  setManualUnitPrice(item, "");
  lookup.choose(item, original);
  assert.equal(payload().grade_price_action, "selected");
  assert.equal(payload().unit_price, "5");
  for (const candidate of [other, original]) {
    item.product_code = candidate.product_code;
    lookup.changed(item);
    lookup.choose(item, candidate);
    assert.equal(payload().unit_price, candidate.unit_price);
    assert.equal(payload().weight_choice, candidate.token);
    assert.equal(payload().grade_price_action, "selected");
  }
  changeCostMode(item, "estimate");
  lookup.clearMode(item);
  item.amount = "2";
  assert.equal(payload().grade_price_action, "selected");
  changeCostMode(item, "weight");
  assert.equal(payload().grade_price_action, "selected");
  setManualUnitPrice(item, "0");
  assert.equal(payload().unit_price, "0");
  assert.ok(!("grade_price_action" in payload()));
});
