import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  bilingualChoices,
  createOptionPickerState,
  exactLabel,
  filterPickerOptions,
  findOption,
  optionKey,
  optionText,
  parsePickerMultiValue,
  pickerNewValue,
  serializePickerMultiValue,
} from "../../static/pages/product_option_picker.js";
import { changesFor, checkDraft, reorder } from "../../static/pages/product_option_draft.js";

test("multi value parsing splits lines, trims and dedupes case-insensitively", () => {
  assert.deepEqual(parsePickerMultiValue("HONDA\r\n toyota \nHONDA\n\nKIA"), ["HONDA", "toyota", "KIA"]);
  assert.deepEqual(parsePickerMultiValue(""), []);
  assert.deepEqual(parsePickerMultiValue(null), []);
});

test("multi serialization writes one value per line", () => {
  assert.equal(serializePickerMultiValue(["HONDA", "TOYOTA"]), "HONDA\nTOYOTA");
  assert.equal(serializePickerMultiValue([]), "");
});

test("multi state adds unique values, removes chips and serializes back to lines", () => {
  const state = createOptionPickerState("multi", "HONDA\nTOYOTA");
  assert.equal(state.add("honda"), false);
  assert.equal(state.add("  KIA "), true);
  assert.equal(state.add("   "), false);
  assert.equal(state.serialized(), "HONDA\nTOYOTA\nKIA");
  assert.equal(state.remove("toyota"), true);
  assert.equal(state.remove("missing"), false);
  assert.equal(state.serialized(), "HONDA\nKIA");
});

test("single state keeps one value and serializes it back", () => {
  const state = createOptionPickerState("single", "Front Left Lower Control Arm");
  assert.equal(state.serialized(), "Front Left Lower Control Arm");
  state.add("Rear Arm");
  assert.deepEqual(state.values, ["Rear Arm"]);
  assert.equal(state.serialized(), "Rear Arm");
  state.set("");
  assert.equal(state.serialized(), "");
});

test("copied product values hydrate multi and single picker state", () => {
  const multi = createOptionPickerState("multi", "");
  multi.set("HYUNDAI\nhyundai\nKIA");
  assert.deepEqual(multi.values, ["HYUNDAI", "KIA"]);
  assert.equal(multi.serialized(), "HYUNDAI\nKIA");

  const single = createOptionPickerState("single", "");
  single.set("1 个球头 2 个衬套");
  assert.equal(single.serialized(), "1 个球头 2 个衬套");
});

test("new-value candidate appears only when the query has no exact match", () => {
  const options = ["HONDA", "TOYOTA"];
  assert.equal(pickerNewValue(" hon ", options), "hon");
  assert.equal(pickerNewValue("honda", options), null);
  assert.equal(pickerNewValue("   ", options), null);
});

test("option filtering matches substrings case-insensitively and keeps all on blank query", () => {
  const options = ["HYUNDAI", "KIA", "Kia Motors"];
  assert.deepEqual(filterPickerOptions(options, "kia"), ["KIA", "Kia Motors"]);
  assert.deepEqual(filterPickerOptions(options, "  "), options);
  assert.deepEqual(filterPickerOptions(options, "vw"), []);
});

test("multi picker macro renders chips inside the combobox before the bare input", () => {
  const macroSource = readFileSync(
    new URL("../../templates/_product_option_fields.html", import.meta.url),
    "utf8",
  );
  const brandMacro = macroSource.slice(
    macroSource.indexOf("{% macro brand_picker"),
    macroSource.indexOf("{% endmacro %}"),
  );
  const comboboxIndex = brandMacro.indexOf("data-picker-combobox");
  const chipsIndex = brandMacro.indexOf("data-picker-chips");
  const inputIndex = brandMacro.indexOf("data-picker-input");
  const dropdownIndex = brandMacro.indexOf("data-picker-dropdown");
  const valueIndex = brandMacro.indexOf("data-picker-value");
  for (const index of [comboboxIndex, chipsIndex, inputIndex, dropdownIndex, valueIndex]) {
    assert.notEqual(index, -1, "brand_picker macro is missing a picker hook");
  }
  assert.ok(comboboxIndex < chipsIndex, "chips host must live inside the combobox container");
  assert.ok(chipsIndex < inputIndex, "chips must render before the inline text input");
  assert.ok(inputIndex < dropdownIndex, "dropdown must stay outside the combobox");
  assert.ok(dropdownIndex < valueIndex, "hidden textarea remains the submitted field");
});

const sampleOptions = [
  { id: 1, kind: "brand", value: "TOYOTA", en: "TOYOTA", zh: "丰田", active: true },
  { id: 2, kind: "brand", value: "TOYOTA OLD", en: "OLD", zh: "旧品牌", active: false, merged_into: 1 },
  { id: 3, kind: "brand", value: "FORD", en: "FORD", zh: "福特", active: false },
  { id: 4, kind: "item", value: "Old arm", en: "Rear arm", zh: "后悬架臂", active: true },
  { id: 5, kind: "product_status", value: "2衬套1球头", en: "Two bushes & joint", zh: "2个衬套 1个球头", active: true },
];

test("old keys resolve renamed or merged options without changing their identity", () => {
  assert.equal(findOption(sampleOptions, "brand", "toyota old").id, 1);
  assert.equal(findOption(sampleOptions, "brand", "ford").active, false);
  assert.equal(findOption(sampleOptions, "item", "Old  arm").en, "Rear arm");
  assert.equal(findOption(sampleOptions, "product_status", "02 个 衬套 1球头").en, "Two bushes & joint");
  assert.equal(optionKey("product_status", "1个橡胶垫"), "1橡胶垫");
});

test("both languages search the same active values, excluding merged and selected brands", () => {
  assert.deepEqual(bilingualChoices(sampleOptions, "brand", [], ""), [sampleOptions[0]]);
  assert.deepEqual(bilingualChoices(sampleOptions, "brand", ["TOYOTA OLD"], "丰"), []);
  assert.deepEqual(bilingualChoices(sampleOptions, "item", [], "悬架"), [sampleOptions[3]]);
  for (const term of ["BUSH", "2衬套1球头", "2个衬套"]) {
    assert.deepEqual(bilingualChoices(sampleOptions, "product_status", [], term), [sampleOptions[4]]);
  }
  assert.equal(exactLabel(sampleOptions[4], "2 衬套 01 个球头"), true);
  assert.equal(exactLabel(sampleOptions[4], "2 衬套"), false);
  assert.equal(exactLabel(sampleOptions[0], "  tOyota "), true);
});

test("copied and edited items display only their own legacy translation until confirmation", () => {
  const row = sampleOptions[3];
  assert.equal(optionText(row, "Old arm", "旧后臂"), "Rear arm / 旧后臂");
  assert.equal(optionText(row, "Old arm", ""), "Rear arm / 中文待补");
  assert.equal(optionText(row, "Another arm", "旧后臂"), "Rear arm / 后悬架臂");
  assert.equal(optionText({ ...row, confirmed: true }, "Old arm", "旧后臂"), "Rear arm / 后悬架臂");
});

test("a reorder keeps the two languages together and omits usage data from writes", () => {
  const source = [sampleOptions[0], sampleOptions[2]];
  const reordered = reorder(source, 1, 0);
  const result = changesFor(source, reordered);
  assert.deepEqual(result.values, [
    { id: 3, en: "FORD", zh: "福特", active: false },
    { id: 1, en: "TOYOTA", zh: "丰田", active: true },
  ]);
  assert.deepEqual(result.impacts, []);
  assert.deepEqual(result.deleted, []);
  assert.equal(source[0].id, 1);
});

test("impact preview distinguishes deletion from merge and requires explicit translation confirmation", () => {
  const item = { ...sampleOptions[3], usage_count: 18, conflicts: [{ zh: "旧臂", count: 18 }] };
  const change = { ...item, zh: "后臂" };
  assert.match(checkDraft([item], [change], "item")[2], /旧译名/);
  const confirmed = { ...change, confirm_translation: true };
  assert.equal(checkDraft([item], [confirmed], "item"), null);
  const result = changesFor([item], [confirmed]);
  assert.equal(result.values[0].confirm_translation, true);
  assert.match(result.impacts[0], /统一译名.*18.*旧臂.*后臂/);
  const alias = { ...sampleOptions[1], merged_into: null, usage_count: 3 };
  const base = [sampleOptions[0], alias, sampleOptions[2]];
  const merged = changesFor(base, [base[0], { ...alias, merged_into: 1 }]);
  assert.deepEqual(merged.deleted, [3]);
  assert.match(merged.impacts[0], /合并.*旧品牌.*3.*丰田/);
  assert.equal(merged.values[1].merged_into, 1);
});
