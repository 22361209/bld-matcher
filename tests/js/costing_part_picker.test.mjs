import assert from "node:assert/strict";
import test from "node:test";
import {applyCostPart, attachPartPicker, beginPartSearch, changeCostMode, componentRestores, currentComponent} from "../../static/pages/costing_part_picker.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";
import {matchPartCategories} from "../../static/pages/costing_part_category.js";
import {blankCostItem, editableCostPayload} from "../../static/pages/costing_edit.js";
import {createWeightLookup} from "../../static/pages/costing_weight_lookup.js";

const part = {
  code: "BOLT023", name: "六角螺栓", material: "8.8级", spec: "M8 × 25", finish: "磷化", supplier: "甲",
  unit_price: "0.2500", weight_g: "12.50", kg_price: "20.0000",
};
const noPrompt = () => assert.fail("empty draft should not require replacement confirmation");

test("category searches resolve only a single match or an exact registered name", () => {
  const rules = new Map([["紧固件", ["螺母", "卡簧"]], ["橡胶件", ["衬套", "防尘罩"]]]);
  const categories = ["紧固件", "橡胶件", "球销", "球壳", "球销总成", "ABS 塑料"];
  const find = query => matchPartCategories(categories, rules, query);
  assert.equal(find("紧").value, "紧固件");
  assert.equal(find(" 卡簧 ").value, "紧固件");
  assert.equal(find("大衬套").value, "橡胶件");
  assert.equal(find("防尘").value, "橡胶件");
  assert.equal(find("ａｂｓ").value, "ABS 塑料");
  assert.equal(find("球销").value, "球销");
  assert.deepEqual(find("球").matches.map(m => m.name), ["球销", "球壳", "球销总成"]);
  assert.equal(find("球").value, undefined);
  assert.equal(find("不存在").value, undefined);
  assert.equal(find("未分类").value, "");
  assert.equal(find("").value, "");
});

test("selecting a part copies only the cost snapshot, converting to per-unit pricing", () => {
  const item = {...blankCostItem(), product_code: "BOL"};
  assert.ok(applyCostPart(item, part, {previousCode: "", confirmReplace: noPrompt}));
  const [saved] = editableCostPayload({items: [item]}).items;
  assert.deepEqual(saved, {
    name: part.name, product_code: part.code, spec: part.spec, category: "", material_attribute: "外购",
    supplier: "甲", unit_price: "0.2500", mode: "unit", quantity: "1", review_note: "",
  });
  assert.equal(item.amount, undefined);
  assert.equal(item.weight, undefined);
});

test("a purchase never assigns a group from the name or procurement category", () => {
  const bush = {...part, name: "大衬套", category: "橡胶件"};
  const matchCategory = name => name === "大衬套" ? "衬套组件" : "";
  for (const category of ["", "包装公共工费", "本体表面处理", "成品运费"]) {
    const item = {...blankCostItem(), category};
    assert.ok(applyCostPart(item, bush, {matchCategory, confirmReplace: () => true}));
    assert.equal(item.category, category);
    assert.equal(item.spec, part.spec);
  }
  const unassigned = blankCostItem();
  assert.ok(applyCostPart(unassigned, {...part, category: "紧固件"}, {matchCategory, confirmReplace: noPrompt}));
  assert.equal(unassigned.category, "");
  for (const category of ["焊接组件", "衬套组件", "球头组件", "成品总装"]) {
    const assigned = {...blankCostItem(), category};
    assert.ok(applyCostPart(assigned, part, {matchCategory, confirmReplace: noPrompt}));
    assert.equal(assigned.category, category);
  }
});

test("a renamed cost category is evaluated by its group, not by words in its display name", () => {
  const matchCategory = () => "悬挂球头";
  const bushing = {...blankCostItem(), category: "单独包装衬套"};
  assert.ok(applyCostPart(bushing, part, {categoryGroup: "衬套组件", matchCategory, confirmReplace: noPrompt}));
  assert.equal(bushing.category, "单独包装衬套");
  const carton = {...blankCostItem(), category: "箱材"};
  assert.ok(applyCostPart(carton, part, {categoryGroup: "外包装", matchCategory, confirmReplace: () => true}));
  assert.equal(carton.category, "箱材");
});

test("an unknown supplier or missing quote does not silently keep the previous price", () => {
  const item = {mode: "unit", id: "stable", supplier: "乙", unit_price: "2", quantity: "0.25",
    product_code: "旧单零件编码", spec: "原规格", remark: "保留", category: "球头组件", material_attribute: "自制"};
  const before = {...item};
  const missing = {...part, supplier: "", unit_price: ""};
  assert.ok(applyCostPart(item, missing, {keepAttribute: true, confirmReplace: (message) => {
    assert.match(message, /未报价/);
    assert.match(message, /旧单零件编码/);
    return true;
  }}));
  assert.deepEqual(item, {...before, name: part.name, product_code: part.code, spec: part.spec, unit_price: "", supplier: ""});
  assert.ok(applyCostPart(item, {...part, unit_price: "0"}, {confirmReplace: () => true}));
  assert.equal(item.unit_price, "0");
});

test("a replacement keeps the live entered price and original row identity", () => {
  const item = {id: "row", mode: "unit", quantity: "3"};
  assert.ok(applyCostPart(item, part, {confirmReplace: noPrompt}));
  item.unit_price = "0.19";
  const [saved] = editableCostPayload({items: [item]}).items;
  assert.equal(saved.id, "row");
  assert.equal(saved.product_code, part.code);
  assert.equal(saved.quantity, "3");
  assert.equal(saved.unit_price, "0.19");
});

test("carton and assembly inputs are independent in each serialized formula", () => {
  for (const mode of ["unit", "weight"]) {
    const item = {mode: "package", units_per_box: "24"};
    const payload = () => editableCostPayload({items: [item]}).items[0];
    changeCostMode(item, mode);
    assert.equal(payload().quantity, "1");
    assert.ok(!("units_per_box" in payload()));
    item.quantity = "2.5";
    changeCostMode(item, "package");
    assert.equal(payload().units_per_box, "24");
    assert.ok(!("quantity" in payload()));
    changeCostMode(item, mode);
    assert.equal(payload().quantity, "2.5");
    assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));
    assert.equal(payload().quantity, "2.5");
  }
});

test("first carton entry requires a count and direct selection never reuses an old part usage", () => {
  const item = {mode: "unit", quantity: "3"};
  changeCostMode(item, "package");
  assert.ok(!item.units_per_box);
  item.units_per_box = "24";
  assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));
  assert.equal(item.quantity, "1");
  assert.ok(!("units_per_box" in editableCostPayload({items: [item]}).items[0]));
  changeCostMode(item, "package");
  assert.equal(item.units_per_box, "24");
  changeCostMode(item, "unit");
  assert.equal(item.quantity, "1");
});

test("converting a saved carton uses one piece until the user enters a new quantity", () => {
  const item = {mode: "package", units_per_box: "24"};
  const choose = () => applyCostPart(item, part, {confirmReplace: () => true});
  assert.ok(choose());
  assert.equal(item.quantity, "1");
  item.quantity = "3";
  assert.ok(choose());
  assert.equal(item.quantity, "3");
});

test("a part without a quote allows entering a price after selection", () => {
  const item = {mode: "unit", quantity: "2"};
  assert.ok(applyCostPart(item, {...part, unit_price: ""}, {confirmReplace: noPrompt}));
  item.unit_price = "1.2350";
  const [saved] = editableCostPayload({items: [item]}).items;
  assert.equal(saved.unit_price, "1.2350");
  assert.equal(saved.product_code, part.code);
  assert.equal(saved.quantity, "2");
});

test("replacing earlier codes, prices including zero, weights or suppliers can be declined", () => {
  for (const changes of [{product_code: "P-1"}, {amount: "0"}, {unit_price: "0"}, {weight_source: {kind: "tube"}},
    {weight: "0.125"}, {supplier: "乙"}, {mode: "package", units_per_box: "20"}]) {
    const item = {...blankCostItem(), ...changes};
    const before = structuredClone(item);
    assert.equal(applyCostPart(item, part, {confirmReplace: () => false}), false);
    assert.deepEqual(item, before);
  }
  const typed = {mode: "fixed", product_code: "BOLT023"};
  assert.equal(applyCostPart(typed, part, {previousCode: "OLD", confirmReplace: (message) => {
    assert.match(message, /OLD/);
    return false;
  }}), false);
});

test("declining a replacement restores the original field and the attached weight", () => {
  const item = {mode: "weight", name: "主板", product_code: "OLD", weight: "0.12", supplier: "甲",
    weight_source: {kind: "stamping", product_code: "OLD"}, weight_choice: "signed", unit_price: "2"};
  const weights = createWeightLookup({items: [item], notify() {}});
  const before = structuredClone(item);
  for (const key of ["name", "product_code"]) {
    const search = beginPartSearch(item, key, weights);
    item[key] = "BOLT";
    if (key === "product_code") {
      weights.changed(item);
      weights.choose(item, {kind: "tube", gross_weight: "3.25", token: "temporary"});
    }
    assert.equal(applyCostPart(item, part, {previousCode: search.code, confirmReplace: () => false}), false);
    search.restore();
    assert.deepEqual(item, before);
    assert.equal(weights.unresolved(), undefined);
  }
});

test("manual Enter in the last row starts a fresh checkpoint without consuming navigation", () => {
  const handlers = {};
  const tbody = {addEventListener(name, fn) { handlers[name] = fn; }};
  const panel = {addEventListener() {}, replaceChildren() {}};
  const target = {matches: () => true, value: "NEXT", setAttribute() {}, removeAttribute() {}};
  const codes = [];
  const previous = globalThis.window;
  globalThis.window = {addEventListener() {}};
  try {
    const close = attachPartPicker(tbody, panel, () => { codes.push(target.value); return {}; });
    handlers.input({target});
    handlers.keydown({target, key: "Enter", preventDefault: noPrompt});
    target.value = "BOL";
    handlers.input({target});
    close();
    assert.deepEqual(codes, ["NEXT", "BOL"]);
  } finally {
    if (previous) globalThis.window = previous;
    else delete globalThis.window;
  }
});

test("changing the purchase does not change a confirmed group", () => {
  for (const attrs of [{category: "本体表面处理"}, {category: "成品运费"}]) {
    const item = {...blankCostItem(), ...attrs};
    assert.equal(applyCostPart(item, part, {confirmReplace: () => true}), true);
    assert.ok(!("quote_role" in editableCostPayload({items: [item]}).items[0]));
    assert.equal(item.category, attrs.category);
  }
});

test("a carton keeps its category but not the box count as assembly usage", () => {
  const item = {mode: "package", category: "外包装", units_per_box: "24", length: "42", strap_rate: "0.06"};
  assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));
  assert.equal(item.quantity, "1");
  assert.equal(item.category, "外包装");
  assert.ok(!("quote_role" in editableCostPayload({items: [item]}).items[0]));
  assert.equal(item.length, undefined);
  assert.equal(item.strap_rate, undefined);
});

test("a late weight response does not restore stale weight or override a newly selected part", async () => {
  const item = {name: "主板", category: "焊接组件", mode: "weight", product_code: "OLD", weight: "0.8", processing_fee: "1", quantity: "2"};
  let resolve;
  const weights = createWeightLookup({items: [item], notify() {}, lookup: () => new Promise((done) => { resolve = done; })});
  weights.changed(item);
  const pending = weights.resolve(item, true);
  assert.ok(applyCostPart(item, part, {confirmReplace: (message) => {
    assert.match(message, /取重来源/);
    return true;
  }}));
  weights.clearMode(item);
  resolve({candidates: [{token: "old", kind: "stamping", gross_weight: "3"}]});
  await pending;
  assert.equal(item.weight_source, undefined);
  assert.equal(item.weight, undefined);
  assert.equal(item.processing_fee, undefined);
  assert.equal(item.scrap_expected, false);
  assert.equal(item.quantity, "2");
  assert.equal(item.unit_price, part.unit_price);
  assert.equal(weights.unresolved(), undefined);
});

const refs = {
  category_aliases: {球头组件: ["球座"], 胶芯: ["衬套"], 内包装: ["内袋"], 包装公共工费: ["装箱工费"], 成品运费: ["配送费"], 外包装: ["纸箱"]},
  category_groups: {球头组件: "球头组件", 胶芯: "衬套组件", 内包装: "内包装", 包装公共工费: "包装公共工费", 成品运费: "成品运费", 外包装: "外包装"},
  category_keys: {球头组件: "球头组件", 胶芯: "custom", 外包装: "外包装"},
  category_versions: {球头组件: 1, custom: 2, 外包装: 1},
  category_context_terms: ["球座"],
};
const seat = {name: "球座", code: "SEAT", unit_price: "2.3", supplier: "", category: "采购目录"};
const savedRow = {id: "row", mode: "fixed", amount: "1"};

function choose(item, part, key = "name") {
  const record = {items: [item]};
  const categories = createLineCategories(refs, record.items);
  const original = beginPartSearch(item, key);
  item[key] = key === "name" ? part.name : part.code;
  assert.ok(applyCostPart(item, part, {
    previousCode: original.code, confirmReplace: () => true, categoryGroup: categories.itemGroup(item),
    onPicked: categories.partSelected, defaultCategory: categories.defaultName,
    matchCategory: name => categories.match(name, item),
  }));
  return editableCostPayload(record, {}, categories).items[0];
}

test("reselecting a purchased package keeps the confirmed category and its identity", () => {
  const part = {...seat, name: "定制小盒", cost_source: {kind: "part", id: "part-1", code: seat.code}};
  for (const category of ["外包装", "内包装"]) {
    const item = {...savedRow, name: part.name, category, mode: "unit", cost_source: part.cost_source};
    const result = choose(item, part);
    assert.equal(item.category, category);
    assert.equal(result.category ?? item.category, category);
  }
});

test("selecting a purchase by name or code never changes a saved category", () => {
  for (const category of ["内包装", "外包装", "包装公共工费", "成品运费", "胶芯", "焊接组件"]) {
    for (const key of ["name", "product_code"]) {
      const item = {...savedRow, category, name: "旧项目"};
      const row = choose(item, seat, key);
      assert.equal(item.category, category);
      assert.ok(!("category" in row));
      assert.equal(row.product_code, seat.code);
      assert.equal(row.quantity, "1");
      assert.equal(row.unit_price, "2.3");
    }
  }
});

test("resuming a component takes only its current exact manufacturing price or keeps the estimate", async () => {
  const source = {kind: "component", id: "ball", origin: "origin", code: "A-1", supplier_id: ""};
  const panel = {dataset: {partLookupUrl: "/costs/references/lookup"}};
  const candidates = [
    {cost_source: {...source, kind: "part"}, unit_price: "99"},
    {cost_source: {...source, id: "other"}, unit_price: "30"},
    {cost_source: {...source, origin: "other"}, unit_price: "30"},
    {cost_source: source, unit_price: "0.333333333333333333", unit_price_fraction: "1/3"},
  ];
  const {fetch, location} = globalThis;
  globalThis.location = {href: "https://example.invalid/"};
  globalThis.fetch = async url => {
    assert.equal(url.searchParams.get("q"), "A-1");
    return {ok: true, json: async () => ({ok: true, candidates})};
  };
  try {
    assert.equal((await currentComponent(panel, source)).unit_price_fraction, "1/3");
    candidates[3].unit_price = "";
    assert.equal(await currentComponent(panel, source), undefined);
    candidates[3].unit_price = "0";
    assert.equal((await currentComponent(panel, source)).unit_price, "0");
  } finally {
    globalThis.fetch = fetch;
    globalThis.location = location;
  }
});

test("a component result belongs only to the latest uninterrupted intent on that row", () => {
  const restoring = componentRestores();
  const select = () => ({value: "unit", isConnected: true, setAttribute() {}, removeAttribute() {}});
  const source = {kind: "component", id: "B"};
  const first = {mode: "estimate", cost_source: source, amount: "20"};
  const second = {...first};
  const control = select();
  const old = restoring.begin(first, control);
  const other = restoring.begin(second, select());
  assert.equal(restoring.cancel(first), true);
  first.amount = "42";
  assert.equal(control.value, "estimate");
  assert.ok(old.signal.aborted);
  control.value = "unit";
  const latest = restoring.begin(first, control);
  assert.equal(old.finish(), false);
  assert.equal(restoring.size, 2);
  assert.equal(other.finish(), true);
  assert.equal(latest.finish(), true);
  assert.equal(first.amount, "42");
  assert.equal(restoring.size, 0);

  const changedSource = restoring.begin(first, control);
  first.cost_source = {...source};
  assert.equal(changedSource.finish(), false);
  const removed = restoring.begin(first, control);
  control.isConnected = false;
  assert.equal(removed.finish(), false);
  const stale = restoring.begin(second, select());
  restoring.clear();
  assert.equal(stale.finish(), false);
  assert.equal(restoring.size, 0);
});
