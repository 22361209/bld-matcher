import assert from "node:assert/strict";
import test from "node:test";
import {editableCostPayload} from "../../static/pages/costing_edit.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";

test("subsequent product-kind switches cannot overwrite an explicit choice made after conversion", () => {
  const items = ["1", "2", "3", "4", "5"].map(id => ({id, name: "焊接工费", category: "焊接组件", amount: "0.45"}));
  const record = {id: "old", kind: "arm", items};
  const refs = {
    bushing_convert_ids: items.map(item => item.id), bushing_excluded_terms: ["袋", "箱"],
    category_defaults: {衬套组件: "衬套组件", 焊接组件: "焊接组件", 成品总装: "成品总装"},
    category_groups: {衬套组件: "衬套组件", 焊接组件: "焊接组件", 成品总装: "成品总装", 专用工费: "成品总装"},
    category_aliases: {衬套组件: [], 焊接组件: [], 成品总装: [], 专用工费: []},
    category_keys: {衬套组件: "衬套组件", 焊接组件: "焊接组件", 成品总装: "成品总装", 专用工费: "custom"},
    category_versions: {衬套组件: 1, 焊接组件: 1, 成品总装: 1, custom: 3},
  };
  const choices = createLineCategories(refs, items);
  items[2].quote_role = "ecoat";
  items[3].name = "ＰＥ 袋";
  assert.equal(choices.changeKind(record, "bushing").size, 4);
  for (const [index, value] of ["成品总装", "专用工费", "焊接组件"].entries()) {
    choices.input(items[index], value);
    assert.ok(choices.commit({dataset: {itemIndex: String(index)}, value, removeAttribute() {}}));
  }
  choices.changeKind(record, "arm");
  choices.changeKind(record, "bushing");
  assert.deepEqual(items.map(item => item.category), ["成品总装", "专用工费", "焊接组件", "焊接组件", "衬套组件"]);
  assert.ok(items.every(item => item.amount === "0.45"));
  const rows = editableCostPayload(record, {kind: "bushing"}, choices).items;
  assert.deepEqual(rows.map(row => row.category_key), ["成品总装", "custom", "焊接组件", undefined, "衬套组件"]);
  assert.deepEqual(rows.map(row => row.category_version), [1, 3, 1, undefined, 1]);
  assert.ok(!("quote_role" in rows[2]));
  assert.ok(!("category" in rows[3]));
});
