import assert from "node:assert/strict";
import test from "node:test";
import {editableCostPayload} from "../../static/pages/costing_edit.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";
import {applyCostPart, beginPartSearch} from "../../static/pages/costing_part_picker.js";

const refs = {
  category_aliases: {球头组件: ["球座"], 胶芯: ["衬套"], 外包装: ["纸箱"]},
  category_groups: {球头组件: "球头组件", 胶芯: "衬套组件", 外包装: "外包装"},
  category_keys: {球头组件: "球头组件", 胶芯: "custom", 外包装: "外包装"},
  category_versions: {球头组件: 1, custom: 2, 外包装: 1},
  category_context_terms: ["球座"],
};
const seat = {name: "球座", code: "SEAT", unit_price: "2.3", supplier: "", category: "采购目录"};
const shared = {id: "left", peer_item_id: "right", pair_kind: "shared", mode: "fixed", amount: "1"};

function choose(item, part, key = "name") {
  const record = {pair: {id: "pair"}, items: [item]};
  const categories = createLineCategories(refs, record.items);
  const original = beginPartSearch(item, key);
  item[key] = key === "name" ? part.name : part.code;
  assert.ok(applyCostPart(item, part, {
    previousCode: original.code, confirmReplace: () => true, categoryGroup: categories.group(item.category),
    matchCategory: name => categories.match(name, item),
  }));
  return editableCostPayload(record, {}, categories).items[0];
}

test("replacing a linked legacy fee matches the part after either the name or code has been typed", () => {
  for (const [category, name] of [["内包", "PE袋"], ["球头", "内袋"], ["外包", "大箱"], ["其他", "配送费"]]) {
    for (const key of ["name", "product_code"]) {
      const row = choose({...shared, category, name}, seat, key);
      assert.equal(row.category, "球头组件");
      assert.equal(row.category_key, "球头组件");
      assert.equal(row.category_version, 1);
      assert.equal(row.selected_part_code, seat.code);
      assert.equal(row.quantity, "1");
      assert.equal(row.unit_price, "2.3");
      assert.ok(!row.quote_role);
    }
  }
});

test("unmatched purchases leave the old fee blank, while an active component remains independent", () => {
  const row = choose({...shared, category: "内包", name: "PE袋", quote_role: "outer"}, {...seat, name: "六角螺栓"});
  assert.equal(row.category, "");
  assert.equal(row.quote_role, "");
  const component = {...shared, category: "胶芯", name: "旧件", category_id: "custom", category_group: "衬套组件"};
  const kept = choose(component, seat);
  assert.equal(component.category, "胶芯");
  assert.equal(kept.selected_part_code, seat.code);
  assert.ok(!("category" in kept));
});

test("a caller with only a name matcher still replaces legacy fees and preserves known components", () => {
  for (const [category, expected] of [["内包", "球头组件"], ["焊接组件", "焊接组件"]]) {
    const item = {...shared, category, name: "旧项目"};
    assert.ok(applyCostPart(item, seat, {confirmReplace: () => true, matchCategory: () => "球头组件"}));
    assert.equal(item.category, expected);
  }
});
