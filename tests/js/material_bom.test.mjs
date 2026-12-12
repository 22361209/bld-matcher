import test from "node:test";
import assert from "node:assert/strict";

import {bomPartCatalog, findBomParts, guardAssemblyExit} from "../../static/pages/material_bom_assembly.js";
import {bomTreeVisibility} from "../../static/pages/material_bom.js";

const rows = [
  {key: "W"},
  {key: "W.A", parent: "W"},
  {key: "W.A.K", parent: "W.A"},
  {key: "W.K2", parent: "W"},
];

test("BOM visibility follows every expanded ancestor", () => {
  let hidden = bomTreeVisibility(rows, new Set());
  assert.deepEqual([...hidden.values()], [false, true, true, true]);

  hidden = bomTreeVisibility(rows, new Set(["W"]));
  assert.deepEqual([...hidden.values()], [false, false, true, false]);

  hidden = bomTreeVisibility(rows, new Set(["W", "W.A"]));
  assert.deepEqual([...hidden.values()], [false, false, false, false]);

  hidden = bomTreeVisibility(rows, new Set(["W.A"]));
  assert.deepEqual([...hidden.values()], [false, true, true, true]);
});

test("assembly lookup matches code first, then name and normalized specification", () => {
  const parts = bomPartCatalog([
    {value: "KA-11", dataset: {name: "主板", kind: "冲压件", spec: "3.5×416×126"}},
    {value: "KA-1", dataset: {name: "加强板", kind: "冲压件", spec: "3×125×100"}},
    {value: "HJ-4", dataset: {name: "KA 支架", kind: "焊接件", spec: ""}},
  ]);
  const lookup = (query, used = []) => findBomParts(parts, query, new Set(used)).map(p => p.code);
  assert.deepEqual(lookup(" ka-1 "), ["KA-1"]);
  assert.deepEqual(lookup("Ka"), ["KA-11", "KA-1", "HJ-4"]);
  assert.deepEqual(lookup("板", ["ka-1"]), ["KA-11"]);
  assert.deepEqual(lookup("3.5 * 416"), ["KA-11"]);
  assert.deepEqual(lookup("416X126"), ["KA-11"]);
  assert.deepEqual(lookup("KA-1", ["ka-1"]), []);
  assert.deepEqual(lookup(""), []);
  assert.deepEqual(lookup("  ", ["hj-4"]), []);
});

test("tube master references keep the existing BOM role and are not re-created", () => {
  const parts = bomPartCatalog([
    {value: "TG-1", dataset: {name: "座管", kind: "焊接座管", spec: ""}},
    {value: "TG-1", dataset: {name: "普通管", kind: "焊接管", spec: "Ø40×50", reference: "1"}},
    {value: "TG-2", dataset: {name: "普通管", kind: "焊接管", spec: "Ø35×30", reference: "1"}},
  ]);
  assert.equal(parts.size, 2);
  assert.equal(parts.get("tg-1").kind, "焊接座管");
  assert.equal(parts.get("tg-1").reference, false);
  assert.equal(parts.get("tg-2").reference, true);
  assert.equal(findBomParts(parts, "40*50", new Set())[0].code, "TG-1");
});

function assemblyExitFixture(isDraft) {
  const view = new EventTarget();
  const page = new EventTarget();
  const visited = [];
  const origin = "http://localhost";
  const pathname = "/materials/items";
  const back = {origin, pathname, href: origin + pathname + "?view=tree&q=KA&page=2"};
  const inputs = [{name: "name", value: isDraft ? "" : "主件", validity: {badInput: false}}];
  const creator = {hidden: true};
  const save = {disabled: false};
  const buttons = {"[data-bom-continue]": new EventTarget(), "[data-bom-discard]": new EventTarget()};
  const dialog = {
    open: false, showModal() { this.open = true; }, close() { this.open = false; },
    querySelector: selector => buttons[selector],
  };
  const form = {
    elements: {namedItem: key => key === "revision" && !isDraft},
    querySelector: () => back, querySelectorAll: () => inputs,
  };
  view.location = {assign: url => visited.push(url)};
  page.ownerDocument = {defaultView: view};
  page.querySelector = () => dialog;
  guardAssemblyExit(page, form, creator, save);
  function navigate(link = back, modifiers = {}) {
    page.closest = () => link;
    return page.dispatchEvent(Object.assign(new Event("click", {cancelable: true}), {button: 0, ...modifiers}));
  }
  function unload() {
    const event = new Event("beforeunload", {cancelable: true});
    Object.defineProperty(event, "returnValue", {writable: true});
    return view.dispatchEvent(event);
  }
  const choose = action => buttons["[data-bom-" + action + "]"].dispatchEvent(new Event("click"));
  return {inputs, creator, save, back, visited, dialog, navigate, choose, unload};
}

test("an empty assembly draft asks before returning and only explicit discard follows the original URL", () => {
  const f = assemblyExitFixture(true);
  assert.equal(f.navigate(f.back, {metaKey: true}), true);
  assert.equal(f.navigate({href: f.back.origin + f.back.pathname}), false);
  assert.equal(f.dialog.open, true);
  f.choose("continue");
  f.inputs[0].value = "草稿";
  assert.equal(f.navigate(), false);
  f.choose("continue");
  assert.equal(f.inputs[0].value, "草稿");
  assert.deepEqual(f.visited, []);
  assert.equal(f.unload(), false);
  f.navigate();
  f.choose("discard");
  assert.deepEqual(f.visited, [f.back.href]);
  assert.equal(f.unload(), true);
});

test("only modified existing assemblies warn, including pending children, until a save is accepted", () => {
  const f = assemblyExitFixture(false);
  assert.equal(f.navigate(), true);
  f.creator.hidden = false;
  assert.equal(f.navigate(), false);
  f.choose("continue");
  f.creator.hidden = true;
  assert.equal(f.unload(), true);
  f.inputs.push({name: "child_code", value: "KA", validity: {badInput: false}});
  assert.equal(f.unload(), false);
  f.save.disabled = true;
  assert.equal(f.unload(), true);
});
