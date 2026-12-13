import assert from "node:assert/strict";
import test from "node:test";
import {matchPartSuppliers, setupSupplierFields, shanghaiDate} from "../../static/pages/costing_part_suppliers.js";
import {matchPartCategories} from "../../static/pages/costing_part_category.js";

test("contacts help search, but only a registered company name can be selected", () => {
  const companies = [
    {id: 1, name: "甲机械厂", contact: "张工"},
    {id: 2, name: "乙五金", contact: "陈工"},
    {id: 3, name: "丙橡胶", contact: "陈工"},
    {id: 4, name: "ABC 配件厂", contact: ""},
  ];
  const find = term => matchPartSuppliers(companies, term);
  assert.equal(find("张").value, "甲机械厂");
  assert.equal(find("ＡＢＣ").value, "ABC 配件厂");
  assert.equal(find("配 件").value, "ABC 配件厂");
  assert.equal(find("陈工").value, undefined);
  assert.deepEqual(find("陈工").matches.map(m => m.name), ["乙五金", "丙橡胶"]);
  assert.equal(find("陌生单位").value, undefined);
  assert.equal(find("").value, undefined);
  assert.equal(find("丙橡胶").value, "丙橡胶");
  assert.equal(matchPartSuppliers(companies.slice(1, 2), "陈工").value, "乙五金");
});

test("an incomplete search cannot accidentally clear a part's category", () => {
  const find = term => matchPartCategories(["球销", "球壳"], new Map([["球销", ["球销", "球肖"]]]), term);
  for (const term of ["分", "类", "未", "未分"]) assert.equal(find(term).value, undefined);
  assert.equal(find("球肖").value, "球销");
  assert.equal(find("未分类").value, "");
  assert.equal(find("").value, "");
});

test("send the selected company title and ID for new prices and an independent preferred supplier", (t) => {
  const input = () => ({
    addEventListener() {}, getAttribute() {}, setAttribute() {}, removeAttribute() {}, setCustomValidity() {},
  });
  const fields = {supplier: input(), price_supplier: input(), preferred: {checked: false}, unit_price: {focus() {}}};
  const original = globalThis.document;
  t.after(() => {
    if (original === undefined) delete globalThis.document;
    else globalThis.document = original;
  });
  globalThis.document = {getElementById: input};
  let quickCreate;
  const picker = setupSupplierFields({
    elements: {namedItem: key => fields[key]},
    querySelector: () => ({addEventListener: (_, callback) => { quickCreate = callback; }}),
  }, {create: complete => complete({id: 7, name: "乙厂"})});
  picker.reset({supplier: "甲厂", prices: [{supplier: "甲厂", supplier_id: 5, current: true}]},
    [{id: 5, name: "甲厂"}, {id: 6, name: "乙厂", contact: "陈工"}]);
  fields.price_supplier.value = "陈工";
  const quote = {price: {}};
  assert.equal(picker.apply(quote), true);
  assert.deepEqual(quote, {price: {supplier_id: 6, supplier: "乙厂"}, supplier_id: 5, supplier: "甲厂"});
  fields.preferred.checked = true;
  const preferred = {price: {}};
  assert.equal(picker.apply(preferred), true);
  assert.deepEqual(preferred, {price: {supplier_id: 6, supplier: "乙厂"}, supplier_id: 6, supplier: "乙厂"});
  quickCreate();
  const registered = {price: {}};
  assert.equal(picker.apply(registered), true);
  assert.deepEqual(registered, {price: {supplier_id: 7, supplier: "乙厂"}, supplier_id: 7, supplier: "乙厂"});
});

test("a new quote uses the current Shanghai business date across midnight", () => {
  assert.equal(shanghaiDate(new Date("2026-12-13T15:59:59Z")), "2026-12-13");
  assert.equal(shanghaiDate(new Date("2026-12-13T16:00:00Z")), "2026-12-14");
});
