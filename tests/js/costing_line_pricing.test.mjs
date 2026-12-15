import test from "node:test";
import assert from "node:assert/strict";
import {blankCostItem, editableCostPayload} from "../../static/pages/costing_edit.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";
import {applyCostPart, attachPartPicker, changeCostMode} from "../../static/pages/costing_part_picker.js";
import {MODES, readOnlyUnitPrice, releaseSource, rememberSource, sourceProblem} from "../../static/pages/costing_line_pricing.js";

const reference = (kind, unit_price) => ({
  name: kind === "tube" ? "内管" : kind === "component" ? "衬套总成" : "衬套",
  code: "B1", supplier: kind === "part" ? "甲" : "", unit_price,
  cost_source: {kind, code: "B1", id: kind + "-1", origin: "source-1", supplier_id: kind === "part" ? "A" : ""},
});
const row = item => editableCostPayload({items: [item]}).items[0];
const pick = (item, part) => assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));

test("a reopened incomplete carton estimate cannot reuse its count or price for a part", () => {
  const item = {mode: "package", units_per_box: "24", unit_price: "12"};
  changeCostMode(item, "estimate");
  item.amount = "1";
  const reopened = structuredClone(row(item));
  const replacement = structuredClone(reopened);
  changeCostMode(reopened, "unit");
  assert.equal(row(reopened).quantity, "1");
  assert.ok(!row(reopened).unit_price);
  pick(replacement, reference("tube", "3"));
  assert.equal(row(replacement).quantity, "1");
  assert.ok(!("estimate_mode" in replacement));
  const restored = structuredClone(row(item));
  changeCostMode(restored, "package");
  assert.deepEqual(row(restored), {mode: "package", units_per_box: "24", unit_price: "12"});
});

test("fixed intermediates and reopened estimates do not turn carton counts into piece usages", () => {
  for (const mode of ["fixed", "estimate"]) {
    const item = {mode, units_per_box: "24", strap_rate: "0", amount: "1"};
    changeCostMode(item, "unit");
    assert.equal(row(item).quantity, "1");
  }
  const carton = {mode: "estimate", estimate_mode: "package", name: "纸箱", category: "外包装", units_per_box: "24", unit_price: "12"};
  changeCostMode(carton, "unit");
  assert.equal(row(carton).quantity, "1");
  assert.ok(!row(carton).unit_price);
  const component = {mode: "estimate", estimate_mode: "unit", name: "球座", quantity: "3", unit_price: "2"};
  pick(component, reference("part", "4"));
  assert.equal(row(component).quantity, "3");
});

test("a self-made component uses its costing group when no component was confirmed, including renamed groups", () => {
  const part = {...reference("component", "12.5"), name: "C800", category_group: "衬套组件"};
  const groups = {后胶芯: "衬套组件", 悬挂球头: "球头组件", 快递: "成品运费"};
  for (const [category, expected] of [["", "后胶芯"], ["快递", "后胶芯"], ["悬挂球头", "悬挂球头"]]) {
    const item = {...blankCostItem(), category};
    const categories = createLineCategories({
      category_groups: groups, category_defaults: {衬套组件: "后胶芯"},
      category_aliases: {后胶芯: [], 悬挂球头: ["C800"], 快递: []},
    }, [item]);
    applyCostPart(item, part, {confirmReplace: () => true, categoryGroup: categories.itemGroup(item),
      matchCategory: categories.match, defaultCategory: categories.defaultName, onPicked: categories.partSelected});
    assert.equal(item.category, expected);
    assert.equal(row(item).cost_source.kind, "component");
    assert.equal(row(item).unit_price, "12.5");
  }
});

test("same-code rows carry the exact selected source and only tube and component prices are read-only", () => {
  const item = {...blankCostItem(), mode: "unit", quantity: "2.5"};
  for (const [kind, price] of [["part", "1.2"], ["tube", "0"], ["component", "4.5"], ["part", null]]) {
    const choice = reference(kind, price);
    pick(item, choice);
    const saved = row(item);
    assert.deepEqual(saved.cost_source, choice.cost_source);
    assert.equal(saved.product_code, "B1");
    assert.equal(saved.quantity, "2.5");
    assert.equal(saved.supplier, choice.supplier);
    assert.equal(saved.unit_price, price ?? "");
    assert.equal(saved.material_attribute, kind === "component" ? "自制" : "外购");
    assert.equal(readOnlyUnitPrice(item), kind !== "part");
    assert.equal(sourceProblem(item), "");
  }
});

test("a read-only selection carries its exact fraction only until replaced or released", () => {
  const item = blankCostItem();
  for (const kind of ["component", "tube"]) {
    pick(item, {...reference(kind, "0.333333333333333333"), unit_price_fraction: "1/3"});
    assert.equal(row(item).picked_price_fraction, "1/3");
    changeCostMode(item, "estimate");
    assert.equal(row(item).picked_price_fraction, "1/3");
    changeCostMode(item, "unit");
    pick(item, reference(kind, "2"));
    assert.equal(row(item).picked_price_fraction, null);
    releaseSource(item);
    assert.ok(!("picked_price_fraction" in row(item)));
  }
  pick(item, {...reference("component", "0.333333333333333333"), unit_price_fraction: "1/3"});
  pick(item, reference("part", "2"));
  assert.ok(!("picked_price_fraction" in row(item)));
  assert.ok(!("picked_price_fraction" in row({
    mode: "unit", cost_source: reference("component").cost_source, unit_price_fraction: "1/3",
  })));
});

test("estimate keeps the chosen source and usage without sending a stale weight choice or scrap request", () => {
  assert.equal(MODES.estimate, "暂估");
  for (const kind of ["part", "tube", "component"]) {
    const item = {...blankCostItem(), mode: "unit", quantity: "3"};
    pick(item, reference(kind, "1.27"));
    Object.assign(item, {weight_choice: "old", weight: "5", scrap_expected: true});
    changeCostMode(item, "estimate");
    item.amount = "0";
    const saved = row(item);
    assert.equal(saved.mode, "estimate");
    assert.equal(saved.amount, "0");
    assert.equal(saved.product_code, "B1");
    assert.deepEqual(saved.cost_source, reference(kind).cost_source);
    assert.equal(saved.unit_price, "1.27");
    assert.equal(saved.quantity, "3");
    for (const key of ["weight", "weight_choice", "scrap_expected"]) assert.ok(!(key in saved));
    assert.equal(readOnlyUnitPrice(item), false);
    const reopened = structuredClone(saved);
    changeCostMode(reopened, "unit");
    assert.equal(row(reopened).unit_price, "1.27");
    assert.equal(row(reopened).quantity, "3");
    assert.ok(!("amount" in row(reopened)));
    assert.equal(readOnlyUnitPrice(reopened), kind !== "part");
  }
});

test("estimate works on every formula and never treats the carton count or a kg price as assembly usage or piece price", () => {
  for (const item of [
    {mode: "weight", weight: "0.5", quantity: "3", processing_fee: "2", unit_price: "4"},
    {mode: "freight", unit_price: "0.52", weight: "6"},
    {mode: "package", unit_price: "9", length: "10", width: "9", height: "8", units_per_box: "24", strap_rate: "0.1"},
    {mode: "fixed", amount: "2"}, {mode: "adjustment", amount: "-4"},
  ]) {
    const original = {...item};
    changeCostMode(item, "estimate");
    if (original.mode === "adjustment") assert.equal(item.amount, "");
    item.amount = "7.12";
    const saved = row(item);
    assert.equal(saved.amount, "7.12");
    changeCostMode(item, original.mode);
    if (!("amount" in original)) assert.deepEqual(row(item), original);
    if (original.mode === "package") {
      pick(saved, reference("tube", "0.2"));
      assert.equal(row(saved).quantity, "1");
    }
    if (original.mode === "weight") {
      changeCostMode(saved, "unit");
      assert.ok(!row(saved).unit_price);
      assert.equal(row(saved).quantity, "3");
    }
  }
});

test("bound identity edits require an explicit replacement or release including after reopening, estimates retain amount", () => {
  const item = {...blankCostItem(), mode: "unit", quantity: "3"};
  pick(item, reference("tube", "3"));
  for (const mode of ["unit", "estimate"]) {
    changeCostMode(item, mode);
    item.amount = "9";
    const saved = row(item);
    rememberSource(saved);
    saved.name = "改名后依旧绑定";
    assert.equal(sourceProblem(saved), "");
    for (const key of ["product_code", "supplier"]) {
      const old = saved[key];
      saved[key] = "其他";
      assert.match(sourceProblem(saved), /重新选择来源.*解除引用/);
      saved[key] = old;
      assert.equal(sourceProblem(saved), "");
    }
    releaseSource(saved);
    assert.equal(sourceProblem(saved), "");
    assert.equal(row(saved).cost_source, null);
    assert.equal(row(saved).unit_price, "");
    assert.equal(readOnlyUnitPrice(saved), false);
    if (mode === "estimate") assert.equal(row(saved).amount, "9");
  }
});

test("the common lookup lists every source for one code and keyboard activation chooses the highlighted identity", async t => {
  const options = [reference("part", "1"), reference("tube", "2"), reference("component", "3")];
  const handlers = {};
  const grid = {getBoundingClientRect: () => ({left: 0, right: 800, top: 0, bottom: 400})};
  const tbody = {addEventListener: (name, fn) => { handlers[name] = fn; }, contains: () => true, closest: () => grid};
  const createElement = () => ({
    children: [], dataset: {}, append(...nodes) { this.children.push(...nodes); },
    setAttribute(key, value) { this[key] = value; }, removeAttribute(key) { delete this[key]; }, scrollIntoView() {},
  });
  const target = {...createElement(), matches: () => true, value: "B1",
    getBoundingClientRect: () => ({top: 50, bottom: 80, left: 0, right: 70})};
  const panel = {id: "source", dataset: {partLookupUrl: "/costs/references/lookup"}, addEventListener() {}, style: {},
    offsetWidth: 350, replaceChildren(...nodes) { this.children = nodes; }};
  const requests = [];
  const globals = {window: {addEventListener() {}}, innerWidth: 960, innerHeight: 640,
    document: {activeElement: target, createElement}, location: {href: "https://test.invalid/costs/new"},
    fetch: async url => { requests.push(url.pathname + url.search); return {ok: true, json: async () => ({ok: true, candidates: options})}; },
  };
  for (const [key, value] of Object.entries(globals)) {
    const before = globalThis[key];
    t.after(() => { if (before === undefined) delete globalThis[key]; else globalThis[key] = before; });
    globalThis[key] = value;
  }
  let selected;
  const close = attachPartPicker(tbody, panel, () => ({}), (input, part) => { selected = part; });
  t.after(close);
  handlers.input({target});
  await new Promise(resolve => setTimeout(resolve, 230));
  assert.deepEqual(requests, ["/costs/references/lookup?q=B1"]);
  assert.deepEqual(panel.children.map(node => node.children[0].textContent.split(" ")[0]), ["零件", "管件", "自制组件成本单"]);
  for (const key of ["ArrowDown", "ArrowDown", "ArrowDown", "ArrowUp", "Enter"]) {
    let used = false;
    handlers.keydown({key, target, preventDefault() { used = true; }});
    assert.equal(used, true, key);
  }
  assert.deepEqual(selected.cost_source, options[1].cost_source);
  assert.equal(panel.hidden, true);
  assert.equal(target["aria-expanded"], "false");
});

test("a selected source replaces the old material attribute when repurposing a saved cost line", () => {
  const item = {...blankCostItem(), mode: "unit", name: "主板", material_attribute: "自制"};
  const tube = {...reference("tube", "3"), material_attribute: "委外加工"};
  applyCostPart(item, tube, {keepAttribute: true, confirmReplace: () => true});
  assert.equal(row(item).material_attribute, "委外加工");
});

test("reopened estimates restore distinct manual fees and negative adjustments, including zero", () => {
  for (const [mode, amount] of [["fixed", "2.5"], ["fixed", "0"], ["adjustment", "-2"]]) {
    const item = {mode, amount, product_code: "001", spec: "M10"};
    changeCostMode(item, "estimate");
    item.amount = "8";
    const saved = row(item);
    assert.equal(saved.amount, "8");
    assert.equal(saved.estimate_amount, amount);
    changeCostMode(saved, mode);
    assert.equal(row(saved).amount, amount);
    assert.equal(row(saved).product_code, "001");
    assert.equal(row(saved).spec, "M10");
    assert.ok(!("estimate_amount" in row(saved)));
  }
});
