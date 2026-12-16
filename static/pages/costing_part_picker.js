import {moveActiveIndex} from "../components/combobox.js";
import {costAmountLabel} from "./costing_numbers.js";
import {MODE_NUMBERS, NUMERIC_FIELDS, rememberSource, sourceName} from "./costing_line_pricing.js";

const trimmed = (value) => String(value ?? "").trim();
const priceLabel = (part) => trimmed(part.unit_price) ? `${costAmountLabel(part.unit_price_display ?? part.unit_price)} 元/件` : "未报价";

// Carton counts, piece usages and prices per kg/box/piece have different units.
// Keep only inputs from the active formula when parking a row as an estimate.
const usesPieces = mode => mode === "unit" || mode === "weight";
function sourceMode(item) {
  const mode = trimmed(item.mode ?? "fixed");
  if (mode !== "estimate") return mode;
  if (item.cost_source) return "unit";
  if (item.estimate_mode) return item.estimate_mode;
  return "fixed";
}

export function changeCostMode(item, mode) {
  if (mode === item.mode) return;
  const previous = sourceMode(item);
  if (mode === "estimate") {
    item.estimate_mode = previous;
    if (previous === "weight") {
      if (typeof item.scrap_expected === "boolean") item.estimate_scrap_expected = item.scrap_expected;
      if (item.weight_source) item.estimate_weight = {...item.weight_source, token: item.weight_choice};
      else if (item.weight_choice === null) item.estimate_weight = null;
    }
    if (["fixed", "adjustment"].includes(previous)) item.estimate_amount = item.amount ?? "";
    for (const key of NUMERIC_FIELDS) {
      if (!MODE_NUMBERS[previous]?.includes(key)) delete item[key];
    }
    if (previous === "adjustment" && Number(item.amount) < 0) item.amount = "";
    item.mode = mode;
    return;
  }
  if (item.mode === "estimate" && previous === "weight" && mode === "weight") {
    const parked = item.estimate_weight;
    if ("estimate_scrap_expected" in item) item.scrap_expected = item.estimate_scrap_expected;
    delete item.weight_choice;
    if (parked && trimmed(parked.product_code).toLowerCase() === trimmed(item.product_code).toLowerCase() &&
        trimmed(parked.gross_weight) === trimmed(item.weight)) {
      item.weight_source = parked;
      const token = parked.token || item.grade_choice;
      if (token) item.weight_choice = token;
      delete item.grade_choice;
    } else if (parked !== undefined) item.weight_choice = null;
  }
  delete item.estimate_weight;
  delete item.estimate_scrap_expected;
  if (item.mode === "estimate" && previous === mode && ["fixed", "adjustment"].includes(mode)) {
    item.amount = item.estimate_amount ?? "";
  }
  delete item.estimate_amount;
  delete item.estimate_mode;
  if (usesPieces(mode) && item.quantity == null) item.quantity = "1";
  if (previous !== mode) {
    delete item.unit_price;
    delete item.weight;
  }
  item.mode = mode;
}

export function beginPartSearch(item, key, weights) {
  const hadField = key in item;
  const previous = item[key];
  const restoreWeight = ["weight", "estimate"].includes(item.mode) ? weights?.checkpoint(item) : null;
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
  const {previousCode, keepAttribute, confirmReplace} = options;
  const original = trimmed(previousCode ?? item.product_code);
  const differentCode = original && original !== part.code;
  const hasCost = trimmed(item.amount) || trimmed(item.unit_price);
  const hasWeight = item.mode === "weight" || item.weight_source || trimmed(item.weight);
  const changeMode = !["fixed", "unit"].includes(item.mode);
  const differentSupplier = trimmed(item.supplier) && trimmed(item.supplier) !== part.supplier;
  if (differentCode || hasCost || hasWeight || changeMode || differentSupplier) {
    const prior = original ? `「${original}」` : "当前明细";
    const price = trimmed(part.unit_price) ? priceLabel(part) : "未报价，单价将留空";
    const warning = hasWeight ? "原重量及取重来源将清除。" : "";
    if (!confirmReplace(`将${prior}替换为${sourceName(part)}「${part.code} ${part.name}」并按件计算？\n${part.supplier || "未指定供应商"} · ${price}。\n${warning}`)) return false;
  }
  const priorMode = sourceMode(item);
  delete item.copy_price_from;
  delete item.estimate_amount;
  delete item.estimate_weight;
  delete item.estimate_scrap_expected;
  delete item.grade_choice;
  delete item.grade_source;
  delete item.auto_grade_price;
  delete item.grade_price_action;
  delete item.estimate_mode;
  const usage = ["unit", "weight"].includes(priorMode) ? trimmed(item.quantity) : "";
  Object.assign(item, {
    name: part.name, spec: part.spec || "", product_code: part.code, supplier: part.supplier || "", mode: "unit",
    unit_price: part.unit_price ?? "", quantity: usage || "1",
  });
  // A component has an explicit group. A purchase name never assigns or changes a category.
  const componentGroup = part.cost_source?.kind === "component" && part.category_group;
  const assign = Boolean(componentGroup && (!trimmed(item.category) ||
    ["内包装", "外包装", "包装公共工费", "成品运费", "本体表面处理"].includes(options.categoryGroup)));
  if (assign) item.category = options.defaultCategory?.(componentGroup) || "";
  options.onPicked?.(item, assign, part);
  if (part.cost_source || !keepAttribute) {
    item.material_attribute = part.material_attribute || (part.cost_source?.kind === "component" ? "自制" : "外购");
  }
  if (part.cost_source || item.cost_source) item.cost_source = part.cost_source ? {...part.cost_source} : null;
  // Reselecting a tube or component can otherwise be indistinguishable from
  // editing the quantity on an existing snapshot.
  if (item.cost_source) {
    item.part_price_mode = item.cost_source.kind === "part" && !trimmed(part.unit_price) ? "manual" : "selected";
  } else delete item.part_price_mode;
  if (["tube", "component"].includes(item.cost_source?.kind)) {
    item.picked_price_fraction = part.unit_price_fraction ?? null;
  } else delete item.picked_price_fraction;
  if (part.unit_price_display != null) item.unit_price_display = part.unit_price_display;
  else delete item.unit_price_display;
  rememberSource(item);
  for (const key of ["weight", "amount", "processing_fee", "strap_rate", "length", "width", "height"]) delete item[key];
  return true;
}

async function lookupParts(panel, query, signal) {
  const url = new URL(panel.dataset.partLookupUrl, location.href);
  url.searchParams.set("q", query);
  const response = await fetch(url, {headers: {Accept: "application/json"}, signal});
  const data = await response.json();
  if (!response.ok || !data.ok || !Array.isArray(data.candidates)) throw new Error("查询失败");
  return data.candidates;
}

// A parked choice is an identity, not a current price. Never substitute a same-code purchase.
export async function currentComponent(panel, source, signal) {
  const timeout = AbortSignal.timeout(15000);
  const parts = await lookupParts(panel, source.code, signal ? AbortSignal.any([signal, timeout]) : timeout);
  return parts.find(part => trimmed(part.unit_price) && ["kind", "id", "code", "origin", "supplier_id"]
    .every(key => part.cost_source?.[key] === source[key]));
}

// Keep the estimate editable until its own lookup succeeds. Aborting alone
// cannot invalidate a response that has already arrived.
export function componentRestores() {
  const pending = new Map();
  const cancel = (item, resetMode = true) => {
    const request = pending.get(item);
    if (!request) return false;
    pending.delete(item);
    request.controller.abort();
    request.target.removeAttribute("aria-busy");
    if (resetMode) request.target.value = item.mode;
    return true;
  };
  return {
    get size() { return pending.size; },
    cancel,
    clear() { for (const item of pending.keys()) cancel(item); },
    begin(item, target) {
      cancel(item, false);
      const source = item.cost_source;
      const controller = new AbortController();
      const request = {target, controller};
      pending.set(item, request);
      target.setAttribute("aria-busy", "true");
      return {
        signal: controller.signal,
        finish() {
          if (pending.get(item) !== request) return false;
          pending.delete(item);
          target.removeAttribute("aria-busy");
          return target.isConnected && target.value === "unit" &&
            item.cost_source === source && item.mode === "estimate";
        },
      };
    },
  };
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
  label.textContent = [sourceName(part), part.code, part.name, part.spec].filter(Boolean).join("  ");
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
    show(request, "正在查找零件、管件和自制组件…");
    const timeout = setTimeout(() => request.controller.abort(), 15000);
    try {
      request.parts = await lookupParts(panel, request.query, request.controller.signal);
      show(request, request.parts.length ? "" : "未找到匹配资料，可继续手填。");
    } catch {
      show(request, "资料查询失败，可继续手填。");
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
