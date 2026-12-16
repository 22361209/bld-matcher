import assert from "node:assert/strict";
import test from "node:test";
import {applyCostReference, blankCostItem, calculationIssues, costAmountLabel, costingListReturnUrl, createCostPreviewGate, createCostTemplate, editableCostPayload, isCostCalculationField, rememberCartonMeasurements} from "../../static/pages/costing_edit.js";
import {costQuantityLabel, setCostInput} from "../../static/pages/costing_numbers.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";

test("preview runs for the line product code and financial inputs, while descriptive edits stay local", () => {
  for (const key of ["code", "name", "kind", "brand", "models", "category", "supplier", "spec", "material_attribute", "remark", "review_note", "approved_cost"]) {
    assert.equal(isCostCalculationField(key), false, key);
  }
  for (const key of ["product_code", "mode", "amount", "unit_price", "quantity", "units_per_box", "weight", "processing_fee",
    "length", "width", "height", "strap_rate", "scrap_unit_price", "scrap_credit_override", "suggested_tax_price_override"]) {
    assert.equal(isCostCalculationField(key), true, key);
  }
});

test("back links keep filters from the same cost list and ignore unrelated or external referrers", () => {
  for (const path of ["/costs", "/"]) {
    const list = new URL(path, "https://example.test");
    const filtered = `${list.href}?q=K8057&sort=updated&page=3`;
    assert.equal(costingListReturnUrl(list, filtered), filtered);
    for (const source of ["", "invalid", "https://example.test/costs/new", "https://another.test" + path]) {
      assert.equal(costingListReturnUrl(list, source), list.href);
    }
  }
});

test("preview gate rejects response arriving after newer user input", () => {
  const gate = createCostPreviewGate();
  const first = gate.current();
  gate.invalidate();
  const second = gate.current();
  assert.equal(gate.accepts(first), false);
  assert.equal(gate.accepts(second), true);
  gate.invalidate();
  assert.equal(gate.accepts(second), false);
});

test("a late preview supplies numeric warnings separately from the editable name and review note", () => {
  const note = "请填写金额";
  const items = [
    {review_note: note, issues: [note, "请填写成本项名称", note]},
    {review_note: "", issues: ["请填写重量"]},
  ];
  const issues = items.flatMap((item, i) => item.issues.map((issue) => `第 ${i + 1} 项：${issue}`));
  const sheetWarning = "废料抵减额超过明细合计，请核对";
  assert.deepEqual(calculationIssues({items, issues: [...issues, sheetWarning]}), {
    rows: [[note], ["请填写重量"]], sheet: [sheetWarning],
  });
  assert.equal(items[0].issues.length, 3);
});

test("write payload preserves zeros, blanks, decimal strings and item identities without client attribution", () => {
  const payload = editableCostPayload({
    id: "old", code: "K0001", version: 7, approved_cost: "0", source_info: {filename: "private"},
    actor: "forged", calculated_cost: "900", theoretical_scrap: "-0.4",
    items: [{id: "item1", name: "<script>", mode: "weight", quantity: "", unit_price: "4.500000001", weight: "0.5", processing_fee: "0", source_info: {row: 8}, line_total: "999", review_note: ""}],
  }, {code: "K0002", approved_cost: "80", scrap_credit_override: ""});
  assert.equal(payload.code, "K0002");
  assert.equal(payload.version, 7);
  assert.equal("approved_cost" in payload, false);
  assert.equal(payload.scrap_credit_override, "");
  assert.equal("scrap_credit" in payload, false);
  assert.equal("theoretical_scrap" in payload, false);
  assert.equal(payload.items[0].id, "item1");
  assert.equal(payload.items[0].quantity, "");
  assert.equal(payload.items[0].unit_price, "4.500000001");
  assert.equal(payload.items[0].name, "<script>");
  assert.equal(payload.id, "old");
  assert.equal("actor" in payload, false);
  assert.equal("source_info" in payload, false);
  assert.equal("source_info" in payload.items[0], false);
  assert.equal("line_total" in payload.items[0], false);
});

test("changing a return row to weight pricing omits inactive negative amount without losing local value", () => {
  const item = {name: "毛坯", mode: "weight", amount: "-2", unit_price: "4", weight: "0.5", quantity: "1"};
  const record = {code: "K0001", items: [item]};
  assert.equal("amount" in editableCostPayload(record).items[0], false);
  assert.equal(item.amount, "-2");
  item.mode = "adjustment";
  const returnPayload = editableCostPayload(record).items[0];
  assert.equal(returnPayload.amount, "-2");
  assert.equal("unit_price" in returnPayload, false);
});

test("suggested price override preserves zero and can return to automatic without sending derived prices", () => {
  const record = {code: "K0001", suggested_tax_price_override: "140", minimum_tax_price: "125", suggested_tax_price: "140", items: []};
  assert.equal(editableCostPayload(record).suggested_tax_price_override, "140");
  const cleared = editableCostPayload(record, {suggested_tax_price_override: ""});
  assert.equal(cleared.suggested_tax_price_override, "");
  assert.equal("minimum_tax_price" in cleared, false);
  assert.equal("suggested_tax_price" in cleared, false);
  assert.equal(editableCostPayload(record, {suggested_tax_price_override: "0"}).suggested_tax_price_override, "0");
});

test("new items and templates require actual costs, and copies do not share mutable rows", () => {
  assert.equal(blankCostItem().amount, "");
  assert.equal(blankCostItem().material_attribute, "自制");
  const rows = [{name: "主板", category: "焊接组件", material_attribute: "自制"},
    {name: "电泳", category: "表面处理", material_attribute: "委外加工"}];
  const first = createCostTemplate(rows);
  const second = createCostTemplate(rows);
  first[0].amount = "8.5";
  assert.equal(second[0].amount, "");
  assert.ok(first.every((item) => item.mode === "fixed"));
  assert.deepEqual(first.map((item) => item.material_attribute), ["自制", "委外加工"]);
});

test("material attribute is optional and explicitly cleared selections are submitted", () => {
  const item = {id: "part", product_code: "P-21", amount: "0", mode: "fixed"};
  const submitted = () => editableCostPayload({items: [item]}).items[0];
  assert.equal("material_attribute" in submitted(), false);
  for (const attribute of ["自制", "外购", "委外加工", ""]) {
    item.material_attribute = attribute;
    assert.equal(submitted().material_attribute, attribute);
    assert.equal(submitted().product_code, "P-21");
  }
});

test("display distinguishes unknown values, actual zero and negative adjustments", () => {
  assert.equal(costAmountLabel("-0.000049"), "0.0000");
  assert.equal(costAmountLabel("-0.0049"), "-0.0049");
  assert.equal(costAmountLabel("-5.00505"), "-5.0051");
  assert.equal(costAmountLabel("999999999999.9949499999999999"), "999,999,999,999.9949");
  assert.equal(costAmountLabel(null), "—");
  assert.equal(costAmountLabel(""), "—");
  assert.equal(costAmountLabel("0"), "0.0000");
  assert.equal(costAmountLabel("-0.4"), "-0.4000");
  assert.equal(costAmountLabel("19.783652"), "19.7837");
});

test("financial and weight inputs show four places and retain the exact saved value", () => {
  for (const key of ["weight", "amount", "unit_price", "processing_fee", "strap_rate", "scrap_credit_override", "suggested_tax_price_override"]) {
    const input = {type: "number", dataset: {itemField: key}};
    setCostInput(input, "0.123456789");
    assert.equal(input.value, "0.1235", key);
    assert.equal(input.dataset.exactDecimal, "0.123456789", key);
  }
  for (const key of ["quantity", "units_per_box", "length", "width", "height"]) {
    const input = {type: "number", dataset: {itemField: key}};
    setCostInput(input, "1.23456789");
    assert.equal(input.value, "1.23", key);
    assert.equal(input.dataset.exactDecimal, "1.23456789", key);
  }
  assert.equal(costQuantityLabel("12"), "12.00");
});

test("choosing a carton keeps its number and specification in separate editable fields", () => {
  const item = {mode: "package", name: "", units_per_box: "12", quantity: "3", strap_rate: "0.06"};
  const reference = {code: "ZX-01", name: "42×31×15.5", category: "外包装", material_attribute: "外购", unit_price: "0",
    length: "42", width: "31", height: "15.5"};
  const expectNoPrompt = () => assert.fail("blank or matching codes need no confirmation");
  assert.equal(applyCostReference(item, reference, expectNoPrompt), true);
  assert.equal(applyCostReference(item, reference, expectNoPrompt), true);
  const [payload] = editableCostPayload({items: [item]}).items;
  assert.deepEqual(payload, {
    mode: "package", name: "纸箱", category: "外包装", product_code: "ZX-01", spec: "42×31×15.5", material_attribute: "外购",
    unit_price: "0", length: "42", width: "31", height: "15.5", units_per_box: "12", strap_rate: "0.06",
  });
});

test("carton prices update only supplied measurements for the same code and specification", () => {
  const item = {mode: "package", name: "加厚箱", category: "外包装", product_code: "BOX-AUDIT", spec: "20×10×10",
    unit_price: "8", units_per_box: "2", strap_rate: "0.5", length: "20", width: "10", height: "10"};
  const reference = {code: item.product_code, name: item.spec, unit_price: "10"};
  const noPrompt = () => assert.fail("same code");
  const original = {...item};
  applyCostReference(item, reference, noPrompt);
  assert.deepEqual(item, {...original, unit_price: "10"});
  applyCostReference(item, {...reference, name: "", length: "21", width: null, height: "  "}, noPrompt);
  assert.deepEqual(item, {...original, unit_price: "10", length: "21"});
  for (const replacement of [{name: "30×15×12"}, {code: "BOX-B"}]) {
    const changed = {...original};
    applyCostReference(changed, {...reference, ...replacement, width: "15"}, () => true);
    const [row] = editableCostPayload({items: [changed]}).items;
    assert.deepEqual([row.length, row.width, row.height, row.units_per_box, row.strap_rate], ["", "15", "", "2", "0.5"]);
  }
  const unnamed = {...original, product_code: "", spec: ""};
  applyCostReference(unnamed, {unit_price: "10"}, noPrompt);
  assert.equal(unnamed.length, "");
});

test("editing the code or specification before selection cannot transfer the old measurements", () => {
  const original = {mode: "package", product_code: "BOX-A", spec: "20×10×10", length: "20", width: "10", height: "10"};
  for (const edit of [{spec: "30×10×10"}, {spec: ""}, {product_code: "BOX-B"}]) {
    const item = {...original};
    rememberCartonMeasurements(item);
    Object.assign(item, edit);
    applyCostReference(item, {code: item.product_code, name: item.spec || "30×10×10", unit_price: "10"}, () => true);
    assert.deepEqual([item.length, item.width, item.height], ["", "", ""]);
  }
  const item = {...original};
  rememberCartonMeasurements(item);
  item.spec = "30×15×12";
  item.length = "30";
  rememberCartonMeasurements(item, ["length"]);
  applyCostReference(item, {code: item.product_code, name: item.spec, unit_price: "10"}, () => true);
  assert.deepEqual([item.length, item.width, item.height], ["30", "", ""]);
});

test("declining a different carton specification leaves every field intact", () => {
  const item = {mode: "package", name: "手填名称", category: "包装", spec: "54×31×22", product_code: "手填编码", unit_price: "9"};
  const original = {...item};
  const reference = {code: "ZX-B", name: "40*20*10", unit_price: "4.5", length: "40", width: "20", height: "10"};
  assert.equal(applyCostReference(item, reference, (message) => {
    assert.match(message, /手填编码/);
    assert.ok(message.includes(reference.name));
    return false;
  }), false);
  assert.deepEqual(item, original);
  assert.equal(applyCostReference(item, reference, () => true), true);
  assert.equal(item.spec, reference.name);
  assert.equal(item.product_code, reference.code);
  assert.equal(item.unit_price, reference.unit_price);
});

test("choosing references can replace defaults while preserving explicit attributes, including blank", () => {
  for (const attribute of ["自制", "委外加工", ""]) {
    const item = {...blankCostItem(), mode: "package", material_attribute: attribute};
    applyCostReference(item, {name: "42×31×15.5", unit_price: "8", material_attribute: "外购"}, () => true, true);
    assert.equal(item.material_attribute, attribute);
  }
  const item = blankCostItem();
  applyCostReference(item, {name: "球座", amount: "2", material_attribute: "外购"});
  assert.equal(item.material_attribute, "外购");
});

test("fixed fee references preserve the row identity and enter a name only when empty", () => {
  const item = {mode: "fixed", name: "自定工费", category: "安装", spec: "12 mm", product_code: "P2"};
  const reference = {name: "安装费", amount: "0"};
  applyCostReference(item, reference);
  assert.deepEqual(item, {mode: "fixed", name: "自定工费", category: "安装", spec: "12 mm", product_code: "P2", amount: "0"});
  item.name = "";
  applyCostReference(item, reference);
  assert.equal(item.name, "安装费");
});

import {createWeightLookup} from "../../static/pages/costing_weight_lookup.js";

test("a material lookup error is shown before a weight can be accepted", async () => {
  const item = {category: "焊接组件", scrap_expected: true, mode: "weight", name: "主板", product_code: "ke1001"};
  const message = "冲压材料资料已变化，请重新按编码取重。";
  const lookup = createWeightLookup({
    items: [item], lookup: async () => ({ok: false, error: message}), notify() {},
  });
  lookup.changed(item);
  assert.equal(await lookup.settle(), item);
  assert.deepEqual(lookup.state(item), {phase: "error", message});
  assert.equal(item.weight, undefined);
});

test("immediate save waits for the last row code and ignores an older lookup response", async () => {
  const item = {category: "焊接组件", scrap_expected: true, mode: "weight", name: "主板", product_code: "A", weight: "7"};
  const requests = new Map();
  const lookup = createWeightLookup({
    items: [item], lookup: (code) => new Promise((resolve) => requests.set(code, resolve)), notify() {},
  });
  const candidate = (code, weight) => ({kind: "stamping", product_code: code, token: code, gross_weight: weight});
  lookup.changed(item);
  const oldRequest = lookup.resolve(item);
  item.product_code = "B";
  lookup.changed(item);
  const submit = lookup.settle();
  requests.get("B")({candidates: [candidate("B", "2")], available: true});
  assert.equal(await submit, undefined);
  requests.get("A")({candidates: [candidate("A", "10")], available: true});
  await oldRequest;
  assert.equal(item.weight, "2");
  const body = editableCostPayload({items: [item], scrap_mode: "auto", scrap_unit_price: "2", scrap_credit_override: "0"});
  assert.equal(body.items[0].weight_choice, "B");
  assert.equal("weight_source" in body.items[0], false);
  assert.equal(body.scrap_credit_override, "0");
  assert.equal("scrap_credit" in body, false);
});

test("missing or ambiguous weight requires a choice, and manual weight can supersede a pending result", async () => {
  const item = {name: "副板", category: "焊接组件", scrap_expected: true, mode: "weight", product_code: "T03", weight: "7"};
  const options = [1, 2].map((n) => ({token: String(n), kind: "stamping", product_code: "T03", gross_weight: String(n)}));
  let reply = {candidates: options, available: true};
  const calls = [];
  const lookup = createWeightLookup({items: [item], lookup: async (code, kind) => {
    calls.push([code, kind]); return reply;
  }, notify() {}});
  lookup.changed(item);
  assert.equal(await lookup.settle(), item);
  assert.deepEqual(calls, [["T03", "stamping"]]);
  assert.equal(item.weight, "7");
  lookup.choose(item, options[1]);
  assert.equal(item.weight, "2");
  assert.equal(item.scrap_expected, true);
  item.product_code = "missing";
  lookup.changed(item);
  reply = {candidates: [], available: false};
  assert.equal(await lookup.settle(), item);
  assert.equal(item.weight, "2");
  lookup.manual(item);
  assert.equal(await lookup.settle(), undefined);
  assert.equal(item.weight_choice, null);
  reply = {candidates: [options[0]], available: true};
  const pending = lookup.resolve(item, true);
  item.weight = "8";
  lookup.manual(item);
  await pending;
  assert.equal(item.weight, "8");
  assert.equal(item.weight_choice, null);
});

test("batch recalculation refreshes existing plate codes, retains the saved specification and skips tubes", async () => {
  const stamp = {category: "焊接组件", name: "旧板", mode: "weight", product_code: "P", weight_source: {kind: "stamping", source_id: "spec-2"}};
  const tube = {category: "焊接组件", name: "焊接管", mode: "weight", product_code: "T", weight: "1"};
  const other = {category: "焊接组件", name: "焊接支架", mode: "weight", product_code: "other", weight: "4"};
  const options = [1, 2].map((n) => ({kind: "stamping", product_code: "P", source_id: "spec-"+n, gross_weight: String(n), token: String(n)}));
  const calls = [];
  const lookup = createWeightLookup({items: [stamp, tube, other], lookup: async (code, kind) => {
    calls.push([code, kind]); return {available: true, candidates: code === "P" ? options : []};
  }, notify() {}});
  await lookup.refreshStamps();
  assert.deepEqual(calls, [["P", "stamping"]]);
  assert.equal(stamp.weight, "2");
  assert.equal(tube.weight, "1");
  assert.equal(other.weight, "4");
  assert.equal(lookup.unresolved(), undefined);
});

test("cost categories only complete a unique match and never inherit invalid input", () => {
  const aliases = {
    焊接组件: ["焊接工费"], 本体表面处理: ["本体电泳"], 衬套组件: ["衬", "大衬套", "胶套"], 球头组件: ["球销"],
    成品总装: ["安装工费"], 内包装: ["内衬"], 外包装: ["纸箱"], 包装公共工费: [], 成品运费: [],
  };
  const original = {id: "saved", category: "焊接组件"};
  const blank = blankCostItem();
  const categories = createLineCategories({category_aliases: aliases}, [original, blank]);
  const keys = ["焊", "电 泳", "衬", "球销", "总装", "内包", "纸箱", "公共", "运"];
  assert.deepEqual(keys.map(categories.match), Object.keys(aliases));
  for (const term of ["包装", "工费", "组件", "韩姐组件", ""]) {
    assert.equal(categories.resolve(blank, term), null);
  }
  assert.equal(categories.inherited(original), "焊接组件");
  assert.equal(categories.inherited(undefined), "");
  const input = {dataset: {itemIndex: "0"}, value: original.category,
    setAttribute(key, value) {this[key] = value;}, removeAttribute(key) {delete this[key];}};
  assert.ok(categories.commit(input));
  input.value = "球";
  assert.ok(categories.commit(input));
  assert.equal(input.value, "球头组件");
  assert.equal(categories.inherited(original), "球头组件");
  input.dataset.itemIndex = "1";
  input.value = "包装";
  assert.equal(categories.commit(input), false);
  assert.equal(input.value, "包装");
  assert.equal(input["aria-invalid"], "true");
  input.value = "外包";
  assert.ok(categories.commit(input));
  assert.equal(input["aria-invalid"], undefined);
  assert.equal(blank.category, "外包装");
});

const directory = {
  category_groups: {焊件: "焊接组件", 底漆: "本体表面处理", 橡胶套: "衬套组件", 后胶套: "衬套组件",
    悬挂球头: "球头组件", 内包装: "内包装", 外箱耗材: "外包装", 专用纸箱: "外包装", 物流: "成品运费"},
  category_defaults: {焊接组件: "焊件", 本体表面处理: "底漆", 衬套组件: "橡胶套", 球头组件: "悬挂球头",
    内包装: "内包装", 外包装: "外箱耗材", 成品运费: "物流"},
  category_shortcuts: {焊: "焊接组件", 表面: "本体表面处理", 衬: "衬套组件", 球: "球头组件", 总装: "成品总装",
    内包: "内包装", 外包: "外包装", 公共: "包装公共工费", 运: "成品运费"},
  category_aliases: {焊件: ["焊接工费", "冲压件", "管件"], 底漆: ["电泳"], 橡胶套: ["大衬套"], 后胶套: ["后衬套", "ABC"],
    悬挂球头: ["球座"], 内包装: ["内袋"], 外箱耗材: ["纸箱"], 专用纸箱: ["定制箱"], 物流: ["运费"]},
  category_context_terms: ["焊接工费", "电泳", "球座", "冲压件", "管件"],
};

test("category keywords never depend on the previous item or product kind", () => {
  const previous = {category: "悬挂球头"};
  const row = {category: "后胶套"};
  const choices = createLineCategories(directory, [previous, row], () => "bushing");
  for (const typed of ["d", "电", "电 泳"]) choices.input(row, typed);
  assert.equal(choices.resolve(row, "电泳"), "底漆");
  for (const [word, name] of Object.entries({焊: "焊件", 焊接组件: "焊件", 表面: "底漆", 球: "悬挂球头",
    衬: "橡胶套", 内包: "内包装", 外包: "外箱耗材", 纸箱: "外箱耗材", 运费: "物流", 运: "物流", "Ａ ＢＣ": "后胶套"})) {
    assert.equal(choices.resolve(row, word), name, word);
  }
  const field = {dataset: {itemIndex: "1"}, value: "电 泳", removeAttribute() {}};
  assert.ok(choices.commit(field));
  assert.equal(row.category, "底漆");
  choices.input(row, "球");
  assert.ok(choices.commit({...field, value: "球"}));
  choices.input(row, "焊接工费");
  assert.equal(choices.resolve(row, "焊接工费"), "焊件");
  for (const term of ["韩姐组件", "公共", "成品总装", "胶套"]) assert.equal(choices.resolve(row, term), null);
});

test("an inactive category still identifies an existing line and cannot be picked on a new line", () => {
  const old = {id: "record", category: "停用胶套"};
  const row = blankCostItem();
  for (const kind of ["arm", "ball", "bushing"]) {
    const choices = createLineCategories(directory, [old, row], () => kind);
    assert.equal(choices.resolve(old, old.category), old.category);
    assert.equal(choices.resolve(row, "焊接工费"), "焊件");
    assert.equal(choices.resolve(row, old.category), null);
  }
});

test("reference fees only set an explicit default if no category was selected", () => {
  const previous = {category: "后胶套"};
  const row = blankCostItem();
  const categories = createLineCategories(directory, [previous, row]);
  const rate = {name: "电泳", category: "底漆", amount: "2"};
  applyCostReference(row, rate, null, false, categories);
  assert.equal(row.category, "底漆");
  row.category = "悬挂球头";
  applyCostReference(row, rate, null, false, categories);
  assert.equal(row.category, "悬挂球头");
  for (const [current, assigned, expected] of [["", "外箱耗材", "外箱耗材"], ["专用纸箱", "外箱耗材", "专用纸箱"],
    ["悬挂球头", "", "悬挂球头"]]) {
    const carton = {mode: "package", category: current};
    applyCostReference(carton, {name: "20×20×15", unit_price: "8", category: assigned}, null, false, categories);
    assert.equal(carton.category, expected);
  }
});

test("switching a saved sheet to bushing only converts the original manufacturing rows and is reversible", () => {
  const pipe = {id: "p", category: "焊件", name: "外管", mode: "fixed", amount: "0.1300"};
  const finish = {id: "f", category: "底漆", name: "电泳", mode: "unit", quantity: "2", unit_price: "0.03"};
  const carton = {id: "c", category: "旧包材", name: "箱子", amount: "0.51"};
  const record = {id: "old", code: "C801102", kind: "arm", items: [pipe, finish, carton]};
  const choices = createLineCategories({...directory, bushing_convert_ids: ["p", "f"]}, record.items);
  const appended = {name: "冲压件", category: "焊件", amount: "3"};
  record.items.unshift(appended);
  const before = structuredClone(record);
  assert.equal(choices.changeKind(record, "ball").size, 0);
  assert.deepEqual([...choices.changeKind(record, "bushing")], [pipe, finish]);
  const payload = editableCostPayload(record, {kind: "bushing"});
  assert.deepEqual(payload.items.map(row => row.category), ["焊件", "橡胶套", "橡胶套", "旧包材"]);
  assert.equal("quote_role" in payload.items[1], false);
  assert.deepEqual([payload.items[1].amount, payload.items[2].quantity, payload.items[2].unit_price], ["0.1300", "2", "0.03"]);
  assert.equal(choices.changeKind(record, "bushing").size, 0);
  finish.remark = "保留当前输入";
  before.items[2].remark = finish.remark;
  choices.changeKind(record, "arm");
  assert.deepEqual(record, before);
  choices.changeKind(record, "bushing");
  choices.input(finish, "外包");
  assert.ok(choices.commit({value: "外包", dataset: {itemIndex: "2"}, removeAttribute() {}}));
  choices.changeKind(record, "ball");
  assert.equal(finish.category, "外箱耗材");
  assert.equal(pipe.category, "焊件");
  choices.changeKind(record, "bushing");
  assert.equal(finish.category, "外箱耗材");
});

test("bushing conversion protects current packaging, shipping, adjustments and uncommitted text", () => {
  const protectedFields = [
    {category: "专用纸箱"}, {category: "物流"}, {category: "内包装"}, {mode: "package"}, {mode: "freight"},
    {mode: "adjustment"}, {},
  ];
  const items = protectedFields.map((_, index) => ({id: String(index), name: "工费", category: "焊件"}));
  const refs = {...directory, bushing_convert_ids: items.map(item => item.id)};
  const choices = createLineCategories(refs, items);
  items.forEach((item, index) => Object.assign(item, protectedFields[index]));
  choices.input(items.at(-1), "包装");
  const before = structuredClone(items);
  assert.equal(choices.changeKind({id: "old", kind: "ball"}, "bushing").size, 0);
  assert.deepEqual(items, before);
});

test("no automatic bushing rewrite on new or existing bushing sheets, or without the active default", () => {
  const item = {id: "1", name: "电泳", category: "底漆"};
  const refs = {...directory, bushing_convert_ids: ["1"]};
  for (const [record, defaults] of [[{kind: "arm"}, directory.category_defaults],
    [{id: "old", kind: "bushing"}, directory.category_defaults], [{id: "old", kind: "arm"}, {}]]) {
    const choices = createLineCategories({...refs, category_defaults: defaults}, [item]);
    assert.equal(choices.changeKind(record, "bushing").size, 0);
    assert.equal(item.category, "底漆");
  }
});

test("a disabled exact match cannot silently bind to a similar component", () => {
  const legacy = {id: "old", category: "圆芯"};
  const fresh = {category: ""};
  const choices = createLineCategories({
    category_aliases: {圆芯装配: ["老芯加工"], 后座: ["支架"]},
    category_disabled_terms: ["圆芯", "老芯", "支架板"],
  }, [legacy, fresh]);
  assert.equal(choices.resolve(legacy, "圆芯"), "圆芯");
  assert.equal(choices.inherited(legacy), "");
  assert.equal(choices.resolve(fresh, " 圆　芯 "), null);
  assert.equal(choices.resolve(fresh, "老芯"), null);
  assert.equal(choices.resolve(fresh, "圆芯装配"), "圆芯装配");
});

test("submit stable keys for explicit selections only, including a reused name", () => {
  const old = {id: "old", category: "衬套支架工费", name: "支架"};
  const fresh = {category: "焊接组件", name: "主板"};
  const sheet = {items: [old, fresh]};
  const choices = createLineCategories({
    category_aliases: {支架工费: [], 衬套支架工费: [], 焊接组件: []},
    category_keys: {支架工费: "new", 衬套支架工费: "original", 焊接组件: "焊接组件"},
    category_versions: {new: 3, original: 4, 焊接组件: 1},
  }, sheet.items);
  const rows = () => editableCostPayload(sheet, {}, choices).items;
  assert.equal("category" in rows()[0], false);
  assert.equal(rows()[1].category_key, "焊接组件");
  choices.input(old, "支架工费");
  assert.ok(choices.commit({value: "支架工费", dataset: {itemIndex: 0}, removeAttribute() {}}));
  assert.equal(rows()[0].category_key, "new");
  assert.equal(rows()[0].category_version, 3);
  choices.input(old, "衬套支架工费");
  assert.equal(rows()[0].category_key, "original");
});

test("a change to material identity invalidates manufacturing totals even without a weight lookup", () => {
  for (const key of ["spec", "material_attribute", "name", "kind"]) {
    assert.equal(isCostCalculationField(key, true), true, key);
    assert.equal(isCostCalculationField(key, false), false, key);
  }
  for (const key of ["remark", "brand", "models", "review_note"]) {
    assert.equal(isCostCalculationField(key, true), false, key);
  }
});

test("an unusable reference never clears a manual price, including an explicit zero", () => {
  for (const mode of ["package", "fixed"]) {
    const item = {mode, amount: "8", unit_price: "0", units_per_box: "2", name: "原行"};
    const before = {...item};
    for (const ref of [{}, {unit_price: "10", amount: "2"}, {unit_price: "", amount: null}]) {
      assert.equal(applyCostReference(item, ref), false);
      assert.deepEqual(item, before);
    }
    const field = mode === "package" ? "unit_price" : "amount";
    assert.ok(applyCostReference(item, {name: "新行", [field]: "10"}));
    assert.equal(item[field], "10");
    assert.equal(item.units_per_box, "2");
  }
});
