import {moveActiveIndex} from "../components/combobox.js";
import {costAmountLabel} from "./costing_numbers.js";

const trimmed = (value) => String(value ?? "").trim();
const priceLabel = (part) => trimmed(part.unit_price) ? `${costAmountLabel(part.unit_price)} 元/件` : "未报价";
// Never infer a selection from a saved or hand-written line. Only the current
// editor can request identity propagation, independently of its editable price.
const picked = new WeakMap();

// Both modes use "quantity". Keep the carton count and assembly usage apart
// even when a user changes the mode before selecting a part.
const quantities = new WeakMap();
export function changeCostMode(item, mode) {
  if ((item.mode === "package") !== (mode === "package")) {
    const saved = quantities.get(item) ?? {};
    if (mode === "package") {
      saved.usage = item.quantity;
      item.quantity = saved.carton ?? "";
    } else {
      saved.carton = item.quantity;
      item.quantity = saved.usage ?? "1";
    }
    quantities.set(item, saved);
  }
  item.mode = mode;
}

export function selectedPartCode(item) {
  const part = picked.get(item);
  if (part && item.mode === "unit" && item.pair_kind !== "local" && item.pair_kind === part.kind &&
      item.peer_item_id === part.peer &&
      item.product_code === part.code && item.name === part.name && item.supplier === part.supplier &&
      item.part_code === part.partCode) return part.code;
}

export function partSelectionProblem(item, savedMode) {
  const part = picked.get(item);
  if (!part || item.pair_kind === "local") return "";
  if (part.kind !== item.pair_kind) return "选件后更改了左右件关系。请重新选择零件确认对侧联动，或在「资料」中改为「本侧独有」。";
  if (item.pair_kind === "handed") return savedMode === "unit" ? "" : "左右对应件需先分别核对按件用量，或在「资料」中改为「本侧独有」。";
  if (item.mode !== "unit") return "共用件换件后需按件计算。请恢复按件计算，或在「资料」中改为「本侧独有」。";
  if (selectedPartCode(item)) return "";
  return "选件后修改了名称、编码或供应商，无法同步对侧零件。请重新选择零件，或在「资料」中改为「本侧独有」。";
}

export function beginPartSearch(item, key, weights) {
  const hadField = key in item;
  const previous = item[key];
  const restoreWeight = key === "product_code" && item.mode === "weight" ? weights.checkpoint(item) : null;
  return {
    code: item.product_code || "",
    restore() {
      if (hadField) item[key] = previous;
      else delete item[key];
      restoreWeight?.();
    },
  };
}

export function applyCostPart(item, part, options) {
  const {previousCode, keepAttribute, confirmReplace, warn, savedMode = item.mode, matchCategory, categoryGroup} = options;
  const linked = item.peer_item_id && item.pair_kind !== "local";
  if (linked && item.pair_kind === "handed" && savedMode !== "unit") {
    warn("左右对应件的编码各自维护。请先核对两侧按件用量并保存计价方式，或改为本侧独有后再选件。");
    return false;
  }
  const original = trimmed(previousCode ?? item.product_code);
  const differentCode = original && original !== part.code;
  const obsoleteCode = trimmed(item.part_code) && trimmed(item.part_code) !== part.code;
  const hasCost = trimmed(item.amount) || trimmed(item.unit_price);
  const hasWeight = item.mode === "weight" || item.weight_source || trimmed(item.weight);
  const changeMode = !["fixed", "unit"].includes(item.mode);
  // An explicitly unresolved group must not be inferred from a reused display name.
  const group = "categoryGroup" in options ? categoryGroup : item.category;
  const component = ["焊接组件", "衬套组件", "球头组件", "成品总装"].includes(group);
  const expense = ["package", "freight"].includes(item.mode) ||
    ["ecoat", "inner", "outer", "packing_shared", "packing_mixed", "freight"].includes(item.quote_role) ||
    (categoryGroup ? !component : /电泳|表面处理|表明处理|包装|纸箱|外箱|运费|运输费/.test(item.category));
  const differentSupplier = trimmed(item.supplier) && trimmed(item.supplier) !== part.supplier;
  if (differentCode || obsoleteCode || hasCost || hasWeight || changeMode || differentSupplier || expense || linked) {
    const prior = original ? `「${original}」` : "当前明细";
    const price = trimmed(part.unit_price) ? priceLabel(part) : "未报价，单价将留空";
    const warning = (hasWeight ? "原重量及取重来源将清除。" : "") +
      (expense ? "原费用归类将清除。" : "") +
      (obsoleteCode ? `原零件编码「${item.part_code}」将清除。` : "");
    const peer = !linked ? "" : item.pair_kind === "handed" ? "保存后对侧联动单价，保留对侧零件。"
      : "保存时对侧共用行也会改用此零件及单价。原装箱数或空用量按 1 件处理。";
    if (!confirmReplace(`将${prior}替换为「${part.code} ${part.name}」并按件计算？\n${part.supplier || "未指定供应商"} · ${price}。\n${warning}${peer}`)) return false;
  }
  // A saved carton with no explicit mode change still holds the old box count.
  const fromCarton = item.mode === "package" || (savedMode === "package" && !quantities.has(item));
  if (fromCarton) quantities.set(item, {carton: item.quantity});
  const usage = !fromCarton && ["unit", "weight"].includes(item.mode) ? trimmed(item.quantity) : "";
  Object.assign(item, {
    name: part.name, product_code: part.code, supplier: part.supplier || "", mode: "unit",
    unit_price: part.unit_price ?? "", quantity: usage || "1",
  });
  // A replacement needs a current cost category even if the old label was nonempty.
  const rematch = !component && (Boolean(matchCategory) || expense || !trimmed(item.category));
  if (expense || (rematch && item.quote_role)) item.quote_role = "";
  if (rematch) item.category = matchCategory?.(part.name) || "";
  if (obsoleteCode) item.part_code = "";
  if (!keepAttribute) item.material_attribute = "外购";
  for (const key of ["weight", "amount", "processing_fee", "strap_rate", "length", "width", "height"]) delete item[key];
  // A saved peer still exists until save, including while the row is temporarily local.
  if (item.peer_item_id) picked.set(item, {peer: item.peer_item_id, kind: item.pair_kind, code: part.code, name: item.name,
    supplier: item.supplier, partCode: item.part_code});
  else picked.delete(item);
  return true;
}

function renderOption(part, id, index) {
  const option = document.createElement("button");
  option.type = "button";
  option.tabIndex = -1;
  option.className = "combobox-option";
  option.id = `${id}-${index}`;
  option.dataset.partIndex = String(index);
  option.setAttribute("role", "option");
  option.setAttribute("aria-selected", "false");
  const label = document.createElement("span");
  label.className = "combobox-option-label";
  label.textContent = [part.code, part.name, part.spec].filter(Boolean).join("  ");
  const detail = document.createElement("span");
  detail.className = "combobox-option-detail";
  const category = part.category !== part.name ? part.category : "";
  detail.textContent = [category, part.material, part.finish, part.supplier, priceLabel(part)].filter(Boolean).join(" · ");
  option.append(label, detail);
  return option;
}

// One floating list for the entire grid. The last row can have no room below
// it inside the scroll container, including when it is the only row.
export function attachPartPicker(tbody, panel, capture, onSelect) {
  const field = '[data-item-field="name"], [data-item-field="product_code"]';
  let search;
  let original;
  const close = () => {
    if (!search) return;
    clearTimeout(search.timer);
    search.controller.abort();
    search.input.setAttribute("aria-expanded", "false");
    search.input.removeAttribute("aria-activedescendant");
    search = null;
    panel.hidden = true;
    panel.replaceChildren();
  };
  const current = (request) => search === request && request.input === document.activeElement &&
    tbody.contains(request.input) && !request.input.disabled && request.query === request.input.value.trim();
  const position = () => {
    if (!search || panel.hidden) return;
    const box = search.input.getBoundingClientRect();
    const grid = tbody.closest("[data-grid-scroll]").getBoundingClientRect();
    if (!current(search) || box.right < grid.left || box.left > grid.right || box.bottom < Math.max(0, grid.top) ||
        box.top > Math.min(innerHeight, grid.bottom)) return close();
    const space = innerHeight - box.bottom - 12;
    const above = space < 220 && box.top - 12 > space;
    panel.style.maxHeight = `${Math.min(260, above ? box.top - 12 : space)}px`;
    panel.style.left = `${Math.max(8, Math.min(box.left, innerWidth - panel.offsetWidth - 8))}px`;
    panel.style.top = `${above ? box.top - panel.offsetHeight - 4 : box.bottom + 4}px`;
  };
  const show = (request, message) => {
    if (!current(request)) return;
    if (message) {
      const note = document.createElement("div");
      note.className = "combobox-empty";
      note.setAttribute("role", "status");
      note.textContent = message;
      panel.replaceChildren(note);
    } else {
      panel.replaceChildren(...request.parts.map((part, index) => renderOption(part, panel.id, index)));
    }
    request.input.setAttribute("aria-expanded", "true");
    panel.hidden = false;
    panel.scrollTop = 0;
    position();
  };
  const lookup = async (request) => {
    if (!current(request)) return;
    show(request, "正在查找零件…");
    const url = new URL(panel.dataset.partLookupUrl, location.href);
    url.searchParams.set("q", request.query);
    const timeout = setTimeout(() => request.controller.abort(), 15000);
    try {
      const response = await fetch(url, {headers: {Accept: "application/json"}, signal: request.controller.signal});
      const data = await response.json();
      if (!response.ok || !data.ok || !Array.isArray(data.candidates)) throw new Error("查询失败");
      request.parts = data.candidates;
      show(request, request.parts.length ? "" : "未找到零件，可继续手填。");
    } catch {
      show(request, "零件查询失败，可继续手填。");
    } finally {
      clearTimeout(timeout);
    }
  };
  const open = (input) => {
    close();
    const query = input.value.trim();
    if (!query || input.disabled) return;
    const request = {input, query, parts: [], index: -1, controller: new AbortController()};
    search = request;
    request.timer = setTimeout(() => lookup(request), 200);
  };
  const choose = (index) => {
    if (!search || !current(search) || !search.parts[index]) return;
    const {input, parts} = search;
    close();
    onSelect(input, parts[index], original);
  };
  tbody.addEventListener("focusin", ({target}) => {
    if (!target.matches(field)) return;
    original = undefined;
  });
  tbody.addEventListener("focusout", ({target}) => {
    if (search?.input === target) close();
  });
  tbody.addEventListener("click", ({target}) => {
    if (target.matches(field) && !search) open(target);
  });
  tbody.addEventListener("input", (event) => {
    if (!event.target.matches(field)) return;
    // Capture the model before the form's bubbling input handler applies manual edits.
    original ??= capture(event.target);
    if (event.isComposing) close();
    else open(event.target);
  });
  tbody.addEventListener("compositionend", ({target}) => {
    if (target.matches(field)) open(target);
  });
  tbody.addEventListener("keydown", (event) => {
    if (!event.target.matches(field) || event.isComposing || event.keyCode === 229 ||
        event.altKey || event.metaKey || event.ctrlKey) return;
    if (event.key === "Enter" && (event.shiftKey || !(search?.index >= 0))) {
      // Even in the last row Enter commits manual input and can resolve a new weight.
      original = undefined;
      close();
      return;
    }
    if (event.shiftKey) return;
    if (event.key === "Escape" && search) {
      event.preventDefault();
      close();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!search) return open(event.target);
      if (!current(search) || !search.parts.length) return;
      event.preventDefault();
      panel.children[search.index]?.setAttribute("aria-selected", "false");
      search.index = moveActiveIndex(search.index, event.key === "ArrowDown" ? 1 : -1, search.parts.length);
      const option = panel.children[search.index];
      option.setAttribute("aria-selected", "true");
      search.input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({block: "nearest"});
    } else if (event.key === "Enter" && search?.index >= 0) {
      event.preventDefault();
      choose(search.index);
    }
  });
  panel.addEventListener("mousedown", (event) => event.preventDefault());
  panel.addEventListener("click", ({target}) => choose(Number(target.closest("[data-part-index]")?.dataset.partIndex)));
  window.addEventListener("resize", position);
  window.addEventListener("scroll", position, true);
  return close;
}
