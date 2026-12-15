import assert from "node:assert/strict";
import test from "node:test";
import {attachCategoryPicker} from "../../static/pages/costing_category_picker.js";
import {createLineCategories} from "../../static/pages/costing_line_category.js";

const catalog = {
  category_defaults: {衬套组件: "衬套组件"},
  category_shortcuts: {衬: "衬套组件"},
  category_aliases: {衬套组件: ["胶套"], 内包装: ["内衬"], 外包装: ["纸箱"], 包装公共工费: ["包装工费"]},
  category_disabled_terms: ["内衬片", "胶"],
};

test("category suggestions and commit use the same priority, inactive terms and renamed defaults", () => {
  const old = {id: "old", category: "内衬片"};
  const choices = createLineCategories(catalog, [old]);
  for (const [term, names] of [
    ["衬", ["衬套组件"]], ["内 衬", ["内包装"]], ["工费", ["包装公共工费"]],
    ["包装", ["内包装", "外包装", "包装公共工费"]], ["内包装", ["内包装"]],
    ["内衬片", []], ["胶", []], ["1234", []], ["　", []],
  ]) {
    assert.deepEqual(choices.candidates(term), names);
    assert.equal(choices.match(term), names.length === 1 ? names[0] : "");
  }
  assert.equal(choices.resolve(old, "内衬片"), "内衬片");
  assert.deepEqual(createLineCategories({...catalog, category_defaults: {}}, []).candidates("衬"), []);
  const renamed = createLineCategories({...catalog, category_defaults: {衬套组件: "橡胶组件"},
    category_aliases: {橡胶组件: [], 内包装: ["内衬"]}}, []);
  assert.deepEqual(renamed.candidates("衬"), ["橡胶组件"]);
});

function mount(t) {
  const element = () => ({
    dataset: {}, style: {}, events: {}, children: [], offsetWidth: 184, offsetHeight: 46, scrollHeight: 44,
    setAttribute(key, value) { this[key] = value; },
    removeAttribute(key) { delete this[key]; },
    addEventListener(type, callback) { this.events[type] = callback; },
    replaceChildren(...children) { this.children = children; },
    contains(child) { return this.children.includes(child); },
    closest() { return this; }, scrollIntoView() {},
    getBoundingClientRect() { return {top: 0, left: 0, bottom: 600, right: 800}; },
  });
  const tbody = element();
  tbody.querySelector = () => ({getBoundingClientRect: () => ({right: 56, bottom: 32})});
  const target = element();
  target.dataset = {itemField: "category", itemIndex: "0"};
  target.getBoundingClientRect = () => ({top: 552, bottom: 580, left: 670, right: 780});
  tbody.replaceChildren(target);
  let panel;
  const view = element();
  const document = {activeElement: target, createElement: element, body: {append(node) { panel = node; }}};
  for (const [key, value] of Object.entries({window: view, document, innerHeight: 600, innerWidth: 800})) {
    const saved = Object.getOwnPropertyDescriptor(globalThis, key);
    t.after(() => saved ? Object.defineProperty(globalThis, key, saved) : delete globalThis[key]);
    globalThis[key] = value;
  }
  const row = {category: ""};
  const categories = createLineCategories(catalog, [row]);
  const picks = [];
  const picker = attachCategoryPicker(tbody, categories.candidates, (input, name) => {
    input.value = name;
    categories.input(row, name);
    assert.equal(categories.commit(input), true);
    picks.push(name);
  });
  picker.bind(target);
  const type = (value, isComposing = false) => {
    target.value = value;
    tbody.events.input({target, isComposing});
    categories.input(row, value);
  };
  const key = (key, extra) => {
    const event = {target, key, preventDefault() { this.defaultPrevented = true; }, ...extra};
    tbody.events.keydown(event);
    return Boolean(event.defaultPrevented);
  };
  return {target, panel, picks, tbody, type, key, view, commit: () => categories.commit(target)};
}

test("category lookup waits for IME completion and leaves Tab and Enter navigation to the grid", t => {
  const {panel, target, tbody, picks, type, key} = mount(t);
  assert.equal(panel.hidden, true);
  type("衬", true);
  assert.equal(panel.hidden, true);
  tbody.events.compositionend({target});
  assert.equal(target.value, "衬");
  assert.equal(target["aria-expanded"], "true");
  assert.deepEqual(panel.children.map(child => child.textContent), ["衬套组件"]);
  assert.equal(panel.style.top, "502px");
  assert.equal(panel.style.left, "608px");
  key("Enter", {isComposing: true});
  key("Enter", {keyCode: 229});
  assert.deepEqual(picks, []);
  assert.equal(key("Tab"), false);
  assert.deepEqual(picks, ["衬套组件"]);
  assert.equal(target["aria-expanded"], "false");
  type("纸箱");
  assert.equal(key("Enter"), false);
  assert.deepEqual(picks, ["衬套组件", "外包装"]);
});

test("ambiguous matches require selection, and mouse, dismissal and invalid input keep rows isolated", t => {
  const {panel, type, key, target, picks, view, commit} = mount(t);
  type("包装");
  assert.equal(target["aria-activedescendant"], undefined);
  key("Enter");
  assert.equal(commit(), false);
  assert.deepEqual(picks, []);
  assert.equal(key("ArrowUp"), true);
  assert.equal(target["aria-activedescendant"], panel.children[2].id);
  key("ArrowDown");
  key("Enter");
  assert.deepEqual(picks, ["内包装"]);
  type("包装");
  panel.events.click({target: panel.children[1]});
  assert.deepEqual(picks, ["内包装", "外包装"]);
  type("包装");
  assert.equal(key("Escape"), true);
  assert.equal(panel.hidden, true);
  type("衬");
  // Scrolled under the sticky row-number column but still within the grid.
  target.getBoundingClientRect = () => ({top: 100, bottom: 128, left: -30, right: 51});
  view.events.scroll();
  assert.equal(panel.hidden, true);
  type("1234");
  assert.equal(panel.hidden, true);
  assert.equal(commit(), false);
  assert.deepEqual(picks, ["内包装", "外包装"]);
});
