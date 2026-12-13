import assert from "node:assert/strict";
import test from "node:test";
import {applyCostPart, attachPartPicker, beginPartSearch, changeCostMode, partSelectionProblem} from "../../static/pages/costing_part_picker.js";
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
    name: part.name, product_code: part.code, category: "", material_attribute: "外购",
    supplier: "甲", unit_price: "0.2500", mode: "unit", quantity: "1", review_note: "",
  });
  assert.equal(item.amount, undefined);
  assert.equal(item.weight, undefined);
});

test("an empty or expense line uses the selected name, never the purchase category", () => {
  const bush = {...part, name: "大衬套", category: "橡胶件"};
  const matchCategory = name => name === "大衬套" ? "衬套组件" : "";
  for (const category of ["", "包装公共工费", "本体表面处理", "成品运费"]) {
    const item = {...blankCostItem(), category};
    assert.ok(applyCostPart(item, bush, {matchCategory, confirmReplace: () => true}));
    assert.equal(item.category, "衬套组件");
    assert.ok(!item.quote_role);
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
  assert.equal(carton.category, "悬挂球头");
});

test("an unknown supplier or missing quote does not silently keep the previous price", () => {
  const item = {mode: "unit", id: "stable", supplier: "乙", unit_price: "2", quantity: "0.25", pair_kind: "shared",
    peer_item_id: "peer", part_code: "旧单零件编码", remark: "保留", category: "球头", material_attribute: "自制"};
  const before = {...item};
  const missing = {...part, supplier: "", unit_price: ""};
  assert.ok(applyCostPart(item, missing, {keepAttribute: true, confirmReplace: (message) => {
    assert.match(message, /未报价/);
    assert.match(message, /对侧/);
    assert.match(message, /旧单零件编码/);
    return true;
  }}));
  assert.deepEqual(item, {...before, name: part.name, product_code: part.code, part_code: "", unit_price: "", supplier: ""});
  assert.ok(applyCostPart(item, {...part, unit_price: "0"}, {confirmReplace: () => true}));
  assert.equal(item.unit_price, "0");
});

test("only an explicit current selection on a linked row requests propagation, with the live entered price", () => {
  const item = {id: "row", peer_item_id: "peer", pair_kind: "shared", mode: "unit", quantity: "3"};
  const payload = () => editableCostPayload({items: [item], pair: {id: "p"}}).items[0];
  assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));
  item.unit_price = "0.19";
  assert.equal(payload().selected_part_code, part.code);
  assert.equal(payload().unit_price, "0.19");
  assert.equal(editableCostPayload({items: [item]}).items[0].selected_part_code, undefined);
  const copy = {...item, selected_part_code: part.code};
  assert.equal(editableCostPayload({items: [copy], pair: {id: "p"}}).items[0].selected_part_code, undefined);
  for (const [key, changed] of Object.entries({name: "手填", supplier: "乙", product_code: "TEMP", mode: "fixed",
    part_code: "P", peer_item_id: "other", pair_kind: "local"})) {
    const prior = item[key];
    item[key] = changed;
    assert.equal(payload().selected_part_code, undefined, key);
    item[key] = prior;
  }
});

test("a paired directional component cannot convert the peer's pricing by selecting a different part", () => {
  const item = {mode: "package", peer_item_id: "other", pair_kind: "handed", quantity: "24"};
  const before = {...item};
  let warning;
  assert.equal(applyCostPart(item, part, {confirmReplace: noPrompt, warn: message => { warning = message; }}), false);
  assert.match(warning, /左右对应件/);
  assert.deepEqual(item, before);
});

test("cartons and assembly usage keep separate quantities before choosing a part", () => {
  for (const relation of [{}, {pair_kind: "local"}, {pair_kind: "shared", peer_item_id: "peer"}]) {
    for (const mode of ["unit", "weight"]) {
      const item = {mode: "package", quantity: "24", ...relation};
      changeCostMode(item, mode);
      assert.equal(item.quantity, "1");
      assert.ok(applyCostPart(item, part, {savedMode: "package", confirmReplace: () => true}));
      assert.equal(item.quantity, "1");
      item.quantity = "2.5";
      changeCostMode(item, "package");
      assert.equal(item.quantity, "24");
      changeCostMode(item, mode);
      assert.ok(applyCostPart(item, part, {savedMode: "package", confirmReplace: () => true}));
      assert.equal(item.quantity, "2.5");
    }
  }
});

test("first carton entry requires a count and direct selection never swaps it for an old part usage", () => {
  const item = {mode: "unit", quantity: "3"};
  changeCostMode(item, "package");
  assert.equal(item.quantity, "");
  item.quantity = "24";
  assert.ok(applyCostPart(item, part, {savedMode: "unit", confirmReplace: () => true}));
  assert.equal(item.quantity, "1");
  changeCostMode(item, "package");
  assert.equal(item.quantity, "24");
  changeCostMode(item, "unit");
  assert.equal(item.quantity, "1");
});

test("a manual change after converting a linked carton must not silently reuse the old carton count", () => {
  const item = {mode: "unit", pair_kind: "shared", peer_item_id: "peer", quantity: "24"};
  const choose = () => applyCostPart(item, part, {savedMode: "package", confirmReplace: () => true});
  assert.equal(partSelectionProblem(item, "package"), "");
  choose();
  assert.equal(item.quantity, "1");
  item.supplier = "其他";
  assert.match(partSelectionProblem(item, "package"), /重新选择零件.*本侧独有/);
  assert.equal(item.supplier, "其他");
  item.pair_kind = "local";
  assert.equal(partSelectionProblem(item, "package"), "");
  item.pair_kind = "shared";
  item.quantity = "3";
  choose();
  assert.equal(item.quantity, "3");
  assert.equal(partSelectionProblem(item, "package"), "");
});

test("a part picked while temporarily local must be confirmed again before replacing the peer", () => {
  const item = {mode: "package", pair_kind: "local", peer_item_id: "peer", quantity: "24"};
  const payload = () => editableCostPayload({items: [item], pair: {id: "p"}}).items[0];
  const choose = (confirmReplace) => applyCostPart(item, part, {savedMode: "package", confirmReplace});
  assert.ok(choose(() => true));
  assert.equal(item.quantity, "1");
  assert.equal(partSelectionProblem(item, "package"), "");
  assert.equal(payload().selected_part_code, undefined);
  item.pair_kind = "shared";
  assert.match(partSelectionProblem(item, "package"), /重新选择零件.*对侧/);
  assert.equal(payload().selected_part_code, undefined);
  assert.equal(choose(() => false), false);
  assert.match(partSelectionProblem(item, "package"), /重新选择零件/);
  assert.ok(choose(message => {
    assert.match(message, /对侧共用行/);
    return true;
  }));
  assert.equal(partSelectionProblem(item, "package"), "");
  assert.equal(payload().selected_part_code, part.code);
});

test("shared unit selections allow entering missing prices but never silently detach an edited identity", () => {
  const item = {mode: "unit", pair_kind: "shared", peer_item_id: "peer", quantity: "2"};
  const payload = () => editableCostPayload({items: [item], pair: {id: "p"}}).items[0];
  assert.ok(applyCostPart(item, {...part, unit_price: ""}, {confirmReplace: () => true}));
  item.unit_price = "1.2350";
  assert.equal(partSelectionProblem(item, "unit"), "");
  assert.equal(payload().unit_price, "1.2350");
  assert.equal(payload().selected_part_code, part.code);
  for (const [key, value] of Object.entries({name: "别名", supplier: "乙", product_code: "P", part_code: "P"})) {
    const before = item[key];
    item[key] = value;
    assert.match(partSelectionProblem(item, "unit"), /重新选择零件.*本侧独有/);
    assert.equal(payload().selected_part_code, undefined);
    item[key] = before;
  }
  item.pair_kind = "local";
  item.supplier = "乙";
  assert.equal(partSelectionProblem(item, "unit"), "");
});

test("replacing earlier codes, prices including zero, weights or suppliers can be declined", () => {
  for (const changes of [{product_code: "P-1"}, {amount: "0"}, {unit_price: "0"}, {weight_source: {kind: "tube"}},
    {weight: "0.125"}, {supplier: "乙"}, {mode: "package", quantity: "20"}]) {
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

test("a replacement cannot be omitted from a quote as an old coating or transport fee", () => {
  for (const attrs of [{category: "表面处理"}, {quote_role: "ecoat"}, {category: "电泳"}, {quote_role: "freight"}]) {
    const item = {...blankCostItem(), ...attrs};
    assert.equal(applyCostPart(item, part, {confirmReplace: () => true}), true);
    assert.equal(item.quote_role, "");
    assert.equal(item.category, "");
  }
});

test("converting a carton does not keep box counts or optional packaging classification", () => {
  const item = {mode: "package", category: "外包装", quote_role: "outer", quantity: "24", length: "42", strap_rate: "0.06"};
  assert.ok(applyCostPart(item, part, {confirmReplace: () => true}));
  assert.equal(item.quantity, "1");
  assert.equal(item.category, "");
  assert.equal(item.quote_role, "");
  assert.equal(item.length, undefined);
  assert.equal(item.strap_rate, undefined);
});

test("a late weight response does not restore stale weight or override a newly selected part", async () => {
  const item = {name: "主板", mode: "weight", product_code: "OLD", weight: "0.8", processing_fee: "1", quantity: "2"};
  let resolve;
  const weights = createWeightLookup({items: [item], notify() {}, lookup: () => new Promise((done) => { resolve = done; })});
  weights.changed(item);
  const pending = weights.resolve(item);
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
