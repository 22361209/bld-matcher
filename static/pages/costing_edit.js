import {createWeightLookup, weightLookupControls, weightSourceDetails, showWeightOrigin} from "./costing_weight_lookup.js";
import {applyCostPart, attachPartPicker, beginPartSearch, changeCostMode, componentRestores, currentComponent} from "./costing_part_picker.js";
import {rowActionButton as rowButton} from "../components/row_action_button.js";
import {createScrapSummary} from "./costing_scrap.js";
import {createLineCategories} from "./costing_line_category.js";
import {attachCategoryPicker} from "./costing_category_picker.js";
import {MODES, MODE_NUMBERS, NUMERIC_FIELDS, readOnlyUnitPrice, releaseSource, rememberSource,
  setManualUnitPrice, sourceDetails, sourceName, sourceProblem} from "./costing_line_pricing.js";
import {costAmountLabel, setCostInput} from "./costing_numbers.js";
export {costAmountLabel} from "./costing_numbers.js";

const text = (value) => (value == null ? "" : String(value));
const COST_FIELDS = ["code", "kind", "name", "brand", "models", "remark", "scrap_unit_price", "scrap_credit_override", "suggested_tax_price_override"];
const ITEM_FIELDS = ["id", "weight_choice", "grade_choice", "scrap_expected", "name", "category", "product_code", "material_attribute", "spec", "supplier", "remark", "mode", ...NUMERIC_FIELDS, "review_note"];
const SUMMARY_INPUTS = new Set(["scrap_unit_price", "scrap_credit_override", "suggested_tax_price_override"]);
const MISSING_ITEM_NAME = "请填写成本项名称";

const MANUFACTURING_INPUTS = new Set(["name", "kind", "spec", "material_attribute"]);
export const isCostCalculationField = (key, manufacturing = false) => key === "product_code" || key === "mode" ||
  NUMERIC_FIELDS.has(key) || SUMMARY_INPUTS.has(key) || manufacturing && MANUFACTURING_INPUTS.has(key);

export const blankCostItem = () => ({name: "", category: "", material_attribute: "自制", mode: "fixed", amount: "", quantity: "1", processing_fee: "0", review_note: ""});

const referencePrice = (mode, option) => mode === "fixed" ? option.amount : option.unit_price;

const cartonDimensions = ["length", "width", "height"];
const measuredFor = new WeakMap();
const cartonIdentity = item => ({code: text(item.product_code).trim(), spec: text(item.spec).trim()});

// Typing a new code or spec does not make existing measurements belong to that carton.
export const rememberCartonMeasurements = (item, fields = cartonDimensions) => {
  const owners = measuredFor.get(item) || {};
  const identity = cartonIdentity(item);
  for (const field of fields) owners[field] = identity;
  measuredFor.set(item, owners);
};

export const applyCostReference = (item, reference, confirmReplace, keepMaterialAttribute = false, categories) => {
  const price = referencePrice(item.mode, reference);
  if (!text(price).trim() || (reference.amount != null && reference.unit_price != null)) return false;
  if (item.mode === "fixed") {
    item.amount = price;
    if (!item.name) item.name = reference.name;
    if (!item.category && item.name === reference.name) {
      item.category = reference.category || "";
    }
    if (!keepMaterialAttribute && item.name === reference.name && reference.material_attribute) {
      item.material_attribute = reference.material_attribute;
    }
    return true;
  }
  if (item.mode !== "package") return false;
  const previous = cartonIdentity(item);
  const partCode = text(reference.code).trim();
  const spec = text(reference.name).trim() || (partCode && previous.code === partCode ? previous.spec : "");
  const matches = box => box.code === partCode && (partCode
    ? !box.spec || !spec || box.spec === spec
    : Boolean(spec) && box.spec === spec);
  const sameCarton = matches(previous);
  if (previous.code && previous.code !== partCode &&
      !confirmReplace(`确认用纸箱「${spec}」替换当前编码「${previous.code}」？`)) return false;
  if (!sameCarton || !item.name) item.name = "纸箱";
  if (!item.category) {
    item.category = reference.category || "";
    categories?.replace(item);
  }
  if (!keepMaterialAttribute && reference.material_attribute) item.material_attribute = reference.material_attribute;
  item.spec = spec;
  item.product_code = partCode;
  item.unit_price = price;
  const owners = measuredFor.get(item);
  for (const key of cartonDimensions) {
    if (text(reference[key]).trim()) item[key] = reference[key];
    else if (!matches(owners?.[key] ?? previous)) item[key] = "";
  }
  rememberCartonMeasurements(item);
  return true;
};

export const createCostTemplate = (rows) => rows.map((row) => ({...blankCostItem(), ...row}));

export const editableCostPayload = (record, values = {}, categories, editorSchema) => {
  const payload = {};
  if (editorSchema) payload.editor_schema = editorSchema;
  COST_FIELDS.forEach((key) => { payload[key] = key in values ? values[key] : record[key] ?? ""; });
  if (record.id) payload.id = record.id;
  else if (record.credit_required === true) payload.credit_required = true;
  if (record.version != null) payload.version = record.version;
  payload.items = (record.items || []).map((item) => {
    const row = Object.fromEntries(ITEM_FIELDS
      .filter((key) => key in item && (!NUMERIC_FIELDS.has(key) || MODE_NUMBERS[item.mode]?.includes(key)))
      .map((key) => [key, item[key]]));
    categories?.writeSelection(item, row);
    if (item.auto_grade_price && ["weight", "estimate"].includes(item.mode)) {
      row.auto_grade_price = true;
      if (item.grade_price_action) row.grade_price_action = item.grade_price_action;
    }
    if (!["weight", "estimate"].includes(item.mode)) delete row.grade_choice;
    if ("cost_source" in item) row.cost_source = item.cost_source;
    if (item.cost_source && item.part_price_mode) row.part_price_mode = item.part_price_mode;
    if (row.part_price_mode === "selected" && "picked_price_fraction" in item) {
      row.picked_price_fraction = item.picked_price_fraction;
    }
    if (item.mode === "estimate") {
      if (item.copy_price_from && item.cost_source) row.copy_price_from = item.copy_price_from;
      if (item.estimate_mode) row.estimate_mode = item.estimate_mode;
      if (item.estimate_amount != null) row.estimate_amount = item.estimate_amount;
      if (item.estimate_mode === "weight" && "estimate_scrap_expected" in item) {
        row.estimate_scrap_expected = item.estimate_scrap_expected;
      }
      // Explicitly detached weights must not be restored from the previous
      // revision or a price token, even when the typed number is identical.
      if (item.estimate_weight === null) row.weight_choice = null;
      else delete row.weight_choice;
      delete row.scrap_expected;
    }
    return row;
  });
  return payload;
};

// A save click never waits for a lookup or a preview. Bind all save actions
// to the inputs behind the displayed totals, including source and row order.
export const createCostPreviewGate = (buttons = [], copying = false) => {
  let serial = 0;
  let displayed = null;
  const key = ({code, name, brand, models, remark, items, ...sheet}) => JSON.stringify({
    ...sheet, code: copying ? code : undefined,
    items: items.map(({remark, ...row}) => row),
  });
  const setDisplayed = value => {
    displayed = value;
    buttons.forEach(button => { button.disabled = value === null; });
  };
  // A disabled button can receive pointerdown, become enabled, then dispatch
  // click on release. Only accept a press that began on this same preview.
  for (const button of buttons) {
    let press = null;
    button.addEventListener("pointerdown", event => {
      press = button.disabled || displayed === null ? null : {id: event.pointerId, serial};
    });
    button.addEventListener("pointercancel", () => { press = null; });
    button.addEventListener("click", event => {
      const start = press;
      press = null;
      if (!event.detail && !event.pointerType) return; // Keyboard and assistive activation.
      if (start?.serial === serial && !button.disabled &&
          (event.pointerId == null || event.pointerId === start.id)) return;
      event.preventDefault();
      event.stopImmediatePropagation(); // Save-and-return calls requestSubmit itself.
    }, true);
  }
  return {
    key,
    current: () => serial,
    accepts: token => token === serial,
    invalidate() {
      serial++;
      setDisplayed(null);
    },
    displayed(token, value) {
      if (token === serial) setDisplayed(value);
    },
    canSave: body => displayed !== null && displayed === key(body),
  };
};

export const costingListReturnUrl = (list, referrer) => {
  try {
    const source = new URL(referrer);
    if (source.origin === list.origin && source.pathname === list.pathname) return source.href;
  } catch { /* Direct visits have no referring page. */ }
  return list.href;
};

const element = (tag, className, content) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (content != null) node.textContent = text(content);
  return node;
};

const issueText = (issue) => typeof issue === "string" ? issue : text(issue?.message || issue?.field || "待核对");

// The server owns numeric validation. Name and review-note warnings follow the
// current inputs, even if an earlier numeric preview only just finished.
export const calculationIssues = (result) => {
  const items = result.items || [];
  const rowMessages = new Set();
  const rows = items.map((item, index) => {
    const messages = (item.issues || []).map(issueText);
    for (const message of messages) rowMessages.add(`第 ${index + 1} 项：${message}`);
    const note = item.review_note ? messages.lastIndexOf(item.review_note) : -1;
    if (note !== -1) messages.splice(note, 1);
    return messages.filter((message) => message !== MISSING_ITEM_NAME);
  });
  const issues = result.issues ?? [];
  return {rows, sheet: issues.map(issueText).filter((message) => !rowMessages.has(message))};
};

const updateRemoveLabel = (row, index, name) => {
  const button = row.querySelector("[data-costing-remove]");
  if (!button) return;
  button.title = `移除第 ${index + 1} 项 ${name || "未命名项目"}`;
  button.setAttribute("aria-label", button.title);
};

const updateDetailsButton = (button) => {
  const open = button.getAttribute("aria-expanded") === "true";
  button.textContent = open ? "收起" : "展开";
  button.setAttribute("aria-label", `第 ${Number(button.dataset.costingDetails) + 1} 项资料 · ${button.textContent}`);
};

const updateRowIssues = (row, item) => {
  const button = row.querySelector("[data-costing-details]");
  const messages = (item.issues || []).map(issueText).join("；") || text(item.review_note);
  button.dataset.issueText = messages;
  button.title = messages;
  updateDetailsButton(button);
  if (button.getAttribute("aria-expanded") === "true") {
    const note = row.nextElementSibling.querySelector("[data-line-issues]");
    note.textContent = messages;
    note.hidden = !messages;
  }
};

export const initializeCostEditor = (form) => {
  let record;
  try { record = JSON.parse(form.dataset.record); } catch (_error) { return; }
  let references = {};
  try { references = JSON.parse(form.dataset.references || "{}"); } catch (_error) { references = {}; }
  record.items = Array.isArray(record.items) ? record.items : [];
  const categories = createLineCategories(references, record.items, () => form.elements.namedItem("kind").value);
  // Older transfers may store the mode with surrounding spaces.
  for (const item of record.items) {
    item.mode = text(item.mode ?? "fixed").trim();
    if (item.mode === "package" || item.estimate_mode === "package") rememberCartonMeasurements(item);
    rememberSource(item);
  }
  const savedOrSelectedAttributes = new WeakSet(record.items.filter((item) => "material_attribute" in item));
  const editable = form.dataset.editable === "true";
  const copying = form.dataset.new === "true" && record.items.length > 0;
  const partPanel = editable && document.querySelector("[data-part-lookup-url]");
  const tbody = form.querySelector("[data-costing-items]");
  const attributeOptions = [["", "—"], ...JSON.parse(tbody.dataset.materialAttributes).map((value) => [value, value])];
  const modeOptions = Object.entries(MODES);
  const scrapSummary = createScrapSummary(form, costAmountLabel, editable);
  const errorBox = form.querySelector("[data-costing-error]");
  const status = form.querySelector("[data-costing-status]");
  const modelCode = form.elements.namedItem("code");
  const savedModes = new WeakMap(record.items.map((item) => [item, item.mode]));
  const rowCount = form.querySelector("[data-costing-row-count]");
  const compactPriceMode = form.querySelector("[data-costing-compact-price-mode]");
  const showsManufacturing = Boolean(form.querySelector('[data-costing-total="manufacturing_cost"]'));
  const retry = form.querySelector("[data-costing-retry]");
  const saveActions = [...form.elements].filter(node => node.matches("[data-costing-save], [data-costing-leave-save]"));
  const gate = createCostPreviewGate(saveActions, copying);
  // An untouched legacy sheet shows its stored price until the user requests a calculation.
  let needsCartonPreview = Boolean(record.id) && record.items.some(item =>
    item.mode === "package" && item.line_total == null && item.unit_price != null && item.units_per_box != null);
  let timer;
  let dirty = false;
  let saving = false;
  let refreshBlocked = false;
  let deleted = null;
  let checks;

  const values = () => Object.fromEntries(COST_FIELDS.map((key) => {
    const input = form.elements.namedItem(key);
    return [key, input?.dataset.exactDecimal ?? input?.value ?? record[key] ?? ""];
  }));
  const payload = () => editableCostPayload(record, values(), categories, form.dataset.editorSchema);
  const snapshot = () => JSON.stringify(payload(), (key, value) => key !== "weight_choice" && (value == null || value === "") ? undefined : value);
  const initialSnapshot = editable ? snapshot() : "";
  const hasUnsavedChanges = () => dirty && (snapshot() !== initialSnapshot ||
    [...form.querySelectorAll('input[type="number"]:invalid')].some((input) => input.validity.badInput));
  const list = new URL(form.dataset.listUrl, window.location.href);
  const backUrl = costingListReturnUrl(list, document.referrer);
  form.querySelectorAll("[data-costing-back]").forEach((link) => { link.href = backUrl; });
  let leaveTo = list.href;
  const leaveDialog = document.querySelector("[data-costing-leave-dialog]");
  let reloadOnRestore = false;
  if (leaveDialog) {
    document.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target.closest("a[href]");
      if (!link || (link.href !== list.href && link.href !== backUrl) ||
          (link.target && link.target !== "_self") || link.hasAttribute("download")) return;
      if (saving) {
        event.preventDefault();
      } else if (hasUnsavedChanges()) {
        event.preventDefault();
        leaveTo = link.href;
        if (!leaveDialog.open) leaveDialog.showModal();
      }
    });
    leaveDialog.querySelector("[data-costing-leave-continue]").addEventListener("click", () => leaveDialog.close());
    leaveDialog.querySelector("[data-costing-leave-discard]").addEventListener("click", () => {
      dirty = false;
      reloadOnRestore = true;
      clearTimeout(timer);
      gate.invalidate();
      leaveDialog.close();
      window.location.assign(leaveTo);
    });
    leaveDialog.querySelector("[data-costing-leave-save]").addEventListener("click", (event) => {
      event.preventDefault();
      leaveDialog.close();
      form.requestSubmit(event.currentTarget);
    });
  }
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && reloadOnRestore) window.location.reload();
  });
  const showError = (message, focus = false) => {
    errorBox.textContent = text(message);
    errorBox.hidden = !message;
    if (message && focus) errorBox.focus();
  };
  form.addEventListener("costing:before-refresh", event => {
    if (!saving && !hasUnsavedChanges()) return;
    event.preventDefault();
    refreshBlocked = true;
    showError(saving ? "正在保存成本，请稍后更新。" : "请先保存成本单的修改，再更新来源价格。", true);
  });
  const validateSources = () => {
    for (const [index, item] of record.items.entries()) {
      const problem = sourceProblem(item);
      if (problem) throw new Error(`第 ${index + 1} 项${problem}`);
    }
  };
  const updateReview = () => {
    if (!checks) return;
    const rows = tbody.querySelectorAll("[data-costing-row]");
    record.items.forEach((item, index) => {
      item.issues = [...checks.rows[index]];
      if (!text(item.name).trim()) item.issues.push(MISSING_ITEM_NAME);
      if (item.review_note) item.issues.push(item.review_note);
      updateRowIssues(rows[index], item);
    });
    form.querySelector("[data-costing-completeness]").textContent = checks.sheet.join("；");
  };
  const updateTotals = (calculated) => {
    checks = calculationIssues(calculated);
    scrapSummary.update(calculated);
    form.querySelectorAll("[data-costing-total]").forEach((node) => {
      const key = node.dataset.costingTotal;
      const value = key === "manufacturing_cost" ? calculated.manufacturing_cost_display ?? calculated[key] : calculated[key];
      node.textContent = costAmountLabel(value);
    });
    const manualPrice = calculated.suggested_tax_price_override != null && calculated.suggested_tax_price_override !== "";
    form.querySelector("[data-costing-price-mode]").textContent = calculated.suggested_tax_price == null ? "" : manualPrice ? "手动定价，成本变化时保留。" : "自动跟随最低售价。";
    compactPriceMode.textContent = calculated.suggested_tax_price == null ? "" : manualPrice ? "手动" : "自动";
    const priceInput = form.elements.namedItem("suggested_tax_price_override");
    priceInput.placeholder = calculated.minimum_tax_price == null ? "留空自动采用最低售价" : `自动：${costAmountLabel(calculated.minimum_tax_price)}`;
    rowCount.textContent = `${record.items.length} 行`;
    tbody.querySelectorAll("[data-line-total]").forEach((node, index) => {
      record.items[index].line_total = calculated.items[index].line_total;
      node.textContent = costAmountLabel(record.items[index].line_total);
    });
    updateReview();
  };
  const scrapToggle = form.querySelector("[data-costing-scrap-toggle]");
  const scrapDetail = document.getElementById(scrapToggle.getAttribute("aria-controls"));
  const showScrapDetail = (open) => {
    scrapDetail.hidden = !open;
    scrapToggle.setAttribute("aria-expanded", String(open));
  };
  scrapToggle.addEventListener("click", () => showScrapDetail(scrapDetail.hidden));
  scrapDetail.addEventListener("invalid", () => showScrapDetail(true), true);
  const pendingTotals = () => {
    if (retry) retry.hidden = true;
    checks = null;
    form.querySelectorAll("[data-costing-total], [data-line-total]").forEach((node) => { node.textContent = "重算中…"; });
    for (const field of ["weight", "complete", "applied"]) form.querySelector(`[data-scrap-${field}]`).textContent = "";
    form.querySelector("[data-linked-scrap]").replaceChildren();
    form.querySelector("[data-costing-completeness]").textContent = "";
    rowCount.textContent = `${record.items.length} 行`;
    compactPriceMode.textContent = "";
    form.querySelector("[data-costing-price-mode]").textContent = "";
    form.elements.namedItem("suggested_tax_price_override").placeholder = "留空自动采用最低售价";
  };
  const post = async (url, body) => {
    const response = await fetch(url, {
      method: "POST", credentials: "same-origin", headers: {
        "Content-Type": "application/json", "Accept": "application/json",
        "X-CSRF-Token": form.querySelector('[name="csrf_token"]').value,
      }, body: JSON.stringify(body),
    });
    let result;
    try { result = await response.json(); } catch (_error) { throw new Error("未收到有效响应，请检查连接后重试。输入内容已保留。"); }
    if (!response.ok || !result.ok) {
      const raw = result.message || result.error;
      const message = typeof raw === "string" ? raw : raw?.message;
      throw new Error(response.status === 409 ? `${message || "此型号已被修改或已存在。"} 当前输入已保留，请另开页面核对。` : message || "操作失败，输入内容已保留。");
    }
    return result;
  };
  const restoring = componentRestores();
  const preview = async () => {
    if (!editable || saving || restoring.size || weights.unresolved()) return;
    const token = gate.current();
    status.textContent = "正在核算…";
    try {
      validateSources();
      const body = payload();
      const key = gate.key(body);
      // The preview endpoint accepts an unnamed draft while its model code is being edited.
      if (!modelCode.validity.valid) body.code = "";
      const result = await post(form.dataset.previewUrl, body);
      if (!gate.accepts(token) || saving) return;
      if (weights.unresolved() || key !== gate.key(payload())) return;
      updateTotals(result.record);
      gate.displayed(token, key);
      needsCartonPreview = false;
      if (!refreshBlocked) showError("");
      status.textContent = hasUnsavedChanges() ? "有未保存修改" : "";
    } catch (error) {
      if (!gate.accepts(token) || saving) return;
      status.textContent = "核算未完成";
      if (retry) retry.hidden = false;
      form.querySelectorAll("[data-costing-total], [data-line-total]").forEach((node) => { node.textContent = "未计算"; });
      showError(error.message);
    }
  };
  const markEdited = () => {
    if (refreshBlocked) {
      refreshBlocked = false;
      showError("");
    }
    dirty = true;
    status.textContent = hasUnsavedChanges() ? "有未保存修改" : "";
  };
  const invalidateCalculation = () => {
    gate.invalidate();
    clearTimeout(timer);
    pendingTotals();
  };
  const scheduleCalculation = () => {
    markEdited();
    invalidateCalculation();
    timer = setTimeout(preview, 350);
  };
  retry?.addEventListener("click", () => {
    invalidateCalculation();
    preview();
  });
  const weights = createWeightLookup({
    items: record.items, available: Boolean(form.dataset.weightLookupUrl),
    categoryGroup: item => categories.itemGroup(item),
    lookup: async (code, kind) => {
      const url = new URL(form.dataset.weightLookupUrl, location.href);
      url.searchParams.set("code", code);
      if (kind) url.searchParams.set("kind", kind);
      const response = await fetch(url, {headers: {Accept: "application/json"}, signal: AbortSignal.timeout(15000)});
      if (!response.ok && response.status !== 422) throw new Error("取重失败");
      return response.json();
    },
    notify: (item, reason) => {
      const index = record.items.indexOf(item);
      const row = tbody.querySelector(`[data-costing-row="${index}"]`);
      if (!row) return;
      row.querySelector("[data-weight-lookup]")?.replaceWith(weightLookupControls(item, index, weights, editable));
      const sourceInfo = row.nextElementSibling?.querySelector(".costing-weight-source");
      if (sourceInfo) sourceInfo.replaceWith(weightSourceDetails(item, weights, editable));
      showWeightOrigin(row, item);
      const phase = weights.state(item)?.phase;
      if (phase === "loading") {
        invalidateCalculation();
        status.textContent = "正在取重…";
      }
      if (["error", "missing", "multiple"].includes(phase)) {
        status.textContent = "请核对重量";
        form.querySelectorAll("[data-costing-total], [data-line-total]").forEach((node) => { node.textContent = "待核对重量"; });
      }
      if (reason) {
        const weight = row.querySelector('[data-item-field="weight"]');
        if (weight && !["manual", "priceReset"].includes(reason)) setCostInput(weight, item.weight);
        const price = row.querySelector('[data-item-field="unit_price"]');
        if (price && (reason === "priceReset" || (reason === "stamping" &&
            (price !== document.activeElement || !price.value && !price.validity.badInput)))) {
          setCostInput(price, item.unit_price);
        }
        if (!saving) scheduleCalculation();
      }
    },
  });
  form.querySelector("[data-refresh-stamps]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      markEdited();
      await weights.refreshStamps();
      if (!weights.unresolved() && !saving) scheduleCalculation();
    } finally {
      button.disabled = false;
    }
  });
  const columns = Array.from(tbody.closest("table").tHead.rows[0].cells, (header) => header.dataset.col);
  const field = (item, index, key, label, options = {}) => {
    const input = element(options.multiline ? "textarea" : "input");
    if (!options.multiline) input.type = NUMERIC_FIELDS.has(key) ? "number" : "text";
    if (NUMERIC_FIELDS.has(key)) {
      input.step = "any"; input.inputMode = "decimal";
      if (!(key === "amount" && item.mode === "adjustment")) input.min = "0";
    } else input.maxLength = key === "remark" ? 2000 : 240;
    input.dataset.itemField = key; input.dataset.itemIndex = index;
    setCostInput(input, item[key], key === "unit_price" && readOnlyUnitPrice(item) ? item.unit_price_display : undefined);
    input.setAttribute("aria-label", `第 ${index + 1} 项 ${label}`);
    input.disabled = !editable;
    if (key === "unit_price" && readOnlyUnitPrice(item)) {
      input.readOnly = true;
      input.title = "引用单价由来源提供，可调整用量或改为暂估。";
      input.placeholder = "未报价";
    }
    if (key === "category") {
      categoryPicker?.bind(input);
      input.autocomplete = "off";
      input.autocapitalize = "off";
      input.setAttribute("autocorrect", "off");
      input.spellcheck = false;
    }
    if (partPanel && (key === "name" || key === "product_code")) {
      input.setAttribute("role", "combobox");
      input.setAttribute("aria-autocomplete", "list");
      input.setAttribute("aria-controls", partPanel.id);
      input.setAttribute("aria-expanded", "false");
      input.autocomplete = "off";
      input.placeholder = "搜索或手填";
      input.title = "输入名称或编码查找零件、管件或自制组件成本单，按方向键选择后回车带入。也可直接手填。";
    }
    if (options.placeholder) input.placeholder = options.placeholder;
    if (options.inline) {
      if (!options.unit) return input;
      const group = element("div", "costing-cell-unit");
      const unit = element("span", "", options.unit);
      unit.setAttribute("aria-hidden", "true");
      group.append(input, unit);
      return group;
    }
    const wrapper = element("label", "", label);
    wrapper.append(input);
    return wrapper;
  };
  const selectField = (item, index, key, label, options) => {
    const select = element("select");
    select.dataset.itemField = key;
    select.dataset.itemIndex = index;
    select.setAttribute("aria-label", `第 ${index + 1} 项 ${label}`);
    select.disabled = !editable;
    for (const [value, caption] of options) {
      const option = element("option", "", caption);
      option.value = value;
      option.selected = value === text(item[key]);
      select.append(option);
    }
    return select;
  };
  const renderRow = (item, index) => {
    const row = element("tr");
    row.dataset.costingRow = index;
    const cells = {};
    for (const key of columns) {
      const cell = element("td");
      cell.dataset.col = key;
      row.append(cell);
      cells[key] = cell;
    }
    const controls = element("div", "costing-row-controls");
    controls.append(element("span", "costing-row-number", index + 1));
    if (editable) {
      const insert = rowButton("+", `在第 ${index + 1} 项下方插入一行`);
      insert.dataset.costingInsert = index;
      const remove = rowButton("−", `移除第 ${index + 1} 项 ${item.name || "未命名项目"}`);
      remove.dataset.costingRemove = index;
      controls.append(insert, remove);
    }
    cells.row.append(controls);
    cells.category.append(field(item, index, "category", "类别", {inline: true}));
    cells.name.append(field(item, index, "name", "项目名称", {inline: true}));
    cells.spec.append(field(item, index, "spec", "规格", {inline: true}));
    cells.product_code.append(field(item, index, "product_code", "编码", {inline: true}), weightLookupControls(item, index, weights, editable));
    if (sourceName(item)) cells.product_code.append(element("small", "costing-reference-kind", sourceName(item)));
    cells.supplier.append(field(item, index, "supplier", "首选供应商", {inline: true}));
    const attribute = selectField(item, index, "material_attribute", "物料属性", attributeOptions);
    if (item.cost_source) attribute.disabled = true;
    cells.material_attribute.append(attribute);
    cells.mode.append(selectField(item, index, "mode", "计价方式", modeOptions));

    const byWeight = item.mode === "weight" || item.mode === "freight";
    const perBox = item.mode === "package";
    const fixed = ["fixed", "estimate", "adjustment"].includes(item.mode);
    const unit = fixed ? "元" : byWeight ? "元/kg" : perBox ? "元/箱" : "元/件";
    const priceLabel = item.mode === "estimate" ? "整行暂估金额" : fixed ? "金额" : perBox ? "纸箱单价" : "单价";
    cells.price.append(field(item, index, fixed ? "amount" : "unit_price", `${priceLabel}（${unit}）`, {inline: true, unit}));
    if (byWeight) cells.usage.append(field(item, index, "weight", "重量（kg）", {inline: true, unit: "kg"}));
    else if (perBox || item.mode === "unit") cells.usage.append(field(item, index, perBox ? "units_per_box" : "quantity", perBox ? "每箱装箱数（件）" : "每件用量", {inline: true, unit: perBox ? "件/箱" : "件"}));
    else cells.usage.append(element("span", "muted-text", item.mode === "estimate" ? "整行合计" : "—"));

    const total = element("strong", "costing-line-total");
    total.dataset.lineTotal = "";
    cells.total.append(total);
    const button = element("button", "link-button costing-details-toggle");
    button.type = "button";
    button.dataset.costingDetails = index;
    button.setAttribute("aria-expanded", "false");
    cells.details.append(button);
    total.textContent = costAmountLabel(item.line_total);
    updateRowIssues(row, item);
    showWeightOrigin(row, item);
    return row;
  };
  const renderDetails = (item, index, issueMessage) => {
    const row = element("tr", "costing-detail-row");
    row.id = `costing-row-details-${index}`;
    const cell = element("td");
    cell.colSpan = columns.length;
    const details = element("div", "costing-detail-fields");
    const note = element("p", "costing-review-note", issueMessage);
    note.dataset.lineIssues = "";
    note.hidden = !issueMessage;
    details.append(note);
    if (item.cost_source || item.mode === "estimate") details.append(sourceDetails(item, index, editable));
    const options = item.mode === "package" ? references.cartons : item.mode === "fixed" ? references.rates : null;
    if (editable && Array.isArray(options) && options.length) {
      const label = element("label", "", item.mode === "package" ? "选择纸箱参考资料" : "选择常用费用参考");
      const referenceSelect = element("select"); referenceSelect.dataset.costingReference = index;
      const placeholder = element("option", "", "选择后带入，可继续修改"); placeholder.value = ""; referenceSelect.append(placeholder);
      options.forEach((option, optionIndex) => {
        const price = costAmountLabel(referencePrice(item.mode, option));
        const entry = element("option", "", `${option.code || ""} ${option.name || ""} · ${price} ${option.price_unit}`);
        entry.value = String(optionIndex);
        referenceSelect.append(entry);
      });
      label.append(referenceSelect); details.append(label);
    }
    if (item.mode === "weight") {
      details.append(weightSourceDetails(item, weights, editable));
      details.append(field(item, index, "processing_fee", "单件加工费（元）", {placeholder: "留空按 0.00"}));
      details.append(field(item, index, "quantity", "每件用量", {placeholder: "留空按 1.00"}));
    }
    if (item.mode === "package") {
      [["length", "纸箱长（cm）"], ["width", "纸箱宽（cm）"], ["height", "纸箱高（cm）"], ["strap_rate", "打包带单价（元 / m）"]].forEach(([key, label]) => details.append(field(item, index, key, label)));
    }
    details.append(field(item, index, "remark", "备注（可选）", {multiline: true}));
    if (item.review_note && editable) {
      const confirm = element("button", "linear-button subtle", "清除核对备注");
      confirm.type = "button";
      confirm.dataset.costingReviewed = index;
      details.append(confirm);
    }
    cell.append(details);
    row.append(cell);
    return row;
  };
  tbody.addEventListener("click", (event) => {
    const button = event.target.closest("[data-costing-details]");
    if (!button) return;
    const row = button.closest("[data-costing-row]");
    const index = Number(button.dataset.costingDetails);
    const open = button.getAttribute("aria-expanded") === "true";
    if (open) {
      row.nextElementSibling.remove();
      button.removeAttribute("aria-controls");
    } else {
      const details = renderDetails(record.items[index], index, button.dataset.issueText);
      row.after(details);
      button.setAttribute("aria-controls", details.id);
    }
    button.setAttribute("aria-expanded", String(!open));
    updateDetailsButton(button);
  });
  const capturePart = (input) => beginPartSearch(record.items[input.dataset.itemIndex], input.dataset.itemField, weights);
  const closePartPicker = partPanel && attachPartPicker(tbody, partPanel, capturePart, (input, part, original) => {
    const index = Number(input.dataset.itemIndex);
    const item = record.items[index];
    if (saving || !item) return;
    const categoryGroup = categories.itemGroup(item);
    const accepted = applyCostPart(item, part, {
      categoryGroup, onPicked: categories.partSelected,
      defaultCategory: categories.defaultName,
      previousCode: original?.code, keepAttribute: savedOrSelectedAttributes.has(item), savedMode: savedModes.get(item),
      confirmReplace: (message) => window.confirm(message),
    });
    if (accepted) weights.clearMode(item);
    else if (original) original.restore();
    else return;
    restoring.cancel(item);
    const row = input.closest("[data-costing-row]");
    if (row.nextElementSibling?.classList.contains("costing-detail-row")) row.nextElementSibling.remove();
    const replacement = renderRow(item, index);
    row.replaceWith(replacement);
    scheduleCalculation();
    const key = !accepted ? input.dataset.itemField : !item.category ? "category"
      : item.unit_price === "" && !readOnlyUnitPrice(item) ? "unit_price" : "quantity";
    const target = replacement.querySelector(`[data-item-field="${key}"]`);
    if (key === "unit_price") target.placeholder = "未报价";
    target.focus();
    target.select();
  });
  const renderItems = () => {
    restoring.clear();
    categoryPicker?.close();
    if (closePartPicker) closePartPicker();
    tbody.replaceChildren(...record.items.map(renderRow));
    if (!record.items.length) {
      const row = element("tr");
      const cell = element("td", "costing-empty-row", "还没有成本明细。");
      cell.colSpan = columns.length;
      if (editable) {
        const serialCell = element("td");
        serialCell.dataset.col = "row";
        const controls = element("div", "costing-row-controls");
        const insert = rowButton("+", "添加第一行成本明细");
        insert.dataset.costingInsert = -1;
        controls.append(insert);
        serialCell.append(controls);
        row.append(serialCell);
        cell.colSpan -= 1;
      }
      row.append(cell);
      tbody.append(row);
    }
  };
  const refreshRows = (focusIndex) => {
    renderItems();
    scheduleCalculation();
    const key = record.items[focusIndex]?.category ? "name" : "category";
    const focusTarget = tbody.querySelector(`[data-costing-row="${focusIndex}"] [data-item-field="${key}"]`)
      || tbody.querySelector("[data-costing-insert]");
    focusTarget?.focus();
  };
  const confirmRelease = item => {
    if (!window.confirm(`解除${sourceName(item)}「${item.cost_source.code}」的引用？将清除引用单价，保留名称、编码和暂估金额。`)) return false;
    restoring.cancel(item);
    releaseSource(item);
    return true;
  };
  const restoreComponent = async (item, target) => {
    const request = restoring.begin(item, target);
    invalidateCalculation();
    status.textContent = "正在读取组件成本，选回暂估可取消。";
    let part;
    try {
      part = await currentComponent(partPanel, item.cost_source, request.signal);
    } catch {
      // Leave the manual estimate intact on lookup failure.
    }
    if (!request.finish()) return;
    if (!part) {
      target.value = item.mode;
      const token = gate.current();
      await preview();
      if (target.isConnected && gate.accepts(token)) showError("未取得该组件的当前制造成本，已保留暂估金额。");
      return;
    }
    item.unit_price = part.unit_price;
    item.unit_price_display = part.unit_price_display;
    item.picked_price_fraction = part.unit_price_fraction ?? null;
    item.part_price_mode = "selected";
    delete item.copy_price_from;
    updateItem(target, true);
  };
  const updateItem = (target, restored = false) => {
    const index = Number(target.dataset.itemIndex);
    const key = target.dataset.itemField;
    if (!Number.isInteger(index) || !record.items[index] || !ITEM_FIELDS.includes(key)) return;
    const item = record.items[index];
    const previous = item[key];
    const cancelled = restoring.cancel(item, key !== "mode");
    const resumingWeight = key === "mode" && previous === "estimate" &&
      item.estimate_mode === "weight" && target.value === "weight";
    if (key === "mode") {
      if (!restored && previous === "estimate" && target.value === "unit" && item.cost_source?.kind === "component") {
        return restoreComponent(item, target);
      }
      if (item.cost_source && !["unit", "estimate"].includes(target.value) && !confirmRelease(item)) {
        target.value = previous;
        if (cancelled) scheduleCalculation();
        return;
      }
      changeCostMode(item, target.value);
    }
    else if (key === "category") categories.input(item, target.value);
    else if (key === "unit_price") setManualUnitPrice(item, target.value);
    else item[key] = target.value;
    if (cartonDimensions.includes(key)) rememberCartonMeasurements(item, [key]);
    const changedCode = key === "product_code" && ["weight", "estimate"].includes(item.mode) && weights.changed(item) !== false;
    if (key === "weight" && item.mode === "weight") weights.manual(item);
    if (key === "mode" && !resumingWeight) {
      if (item.mode === "weight") {
        weights.changed(item, false);
        weights.resolve(item);
      } else if (previous === "weight") weights.clearMode(item);
    }
    if (key === "material_attribute") savedOrSelectedAttributes.add(record.items[index]);
    if (key === "category") {
      target.removeAttribute("aria-invalid");
      target.dataset.categoryEdited = "true";
      invalidateCalculation();
    }
    if (key === "name") updateRemoveLabel(target.closest("[data-costing-row]"), index, target.value);
    if (key === "mode") {
      const row = target.closest("[data-costing-row]");
      if (row.nextElementSibling?.classList.contains("costing-detail-row")) row.nextElementSibling.remove();
      const replacement = renderRow(record.items[index], index);
      row.replaceWith(replacement);
      replacement.querySelector('[data-item-field="mode"]').focus();
    }
    if (key === "weight" && item.mode === "weight") return; // The manual choice already requested a preview.
    if (changedCode && item.mode === "weight") {
      invalidateCalculation();
      markEdited();
    } else if (cancelled || isCostCalculationField(key, showsManufacturing) || key === "supplier") scheduleCalculation();
    else {
      markEdited();
      if (key === "name" && Boolean(text(previous).trim()) !== Boolean(target.value.trim())) updateReview();
    }
  };
  const updateHeader = (key) => {
    if (key === "kind") {
      const changed = categories.changeKind(record, form.elements.namedItem("kind").value);
      if (changed.size) tbody.querySelectorAll('[data-item-field="category"]').forEach(input => {
        const index = Number(input.dataset.itemIndex);
        const item = record.items[index];
        if (!changed.has(item)) return;
        input.value = item.category ?? "";
        input.removeAttribute("aria-invalid");
      });
    }
    if (key === "code") {
      const code = modelCode.value.trim();
      modelCode.setCustomValidity(!code ? "请填写型号。" : /\s/.test(code) ? "型号中不能含空格。" : "");
    }
    if (key === "kind" || SUMMARY_INPUTS.has(key) || (copying && key === "code")) scheduleCalculation();
    else {
      markEdited();
    }
  };
  form.addEventListener("input", (event) => {
    if (!editable || saving) return;
    if ("exactDecimal" in event.target.dataset) event.target.dataset.exactDecimal = event.target.value;
    if (event.target.dataset.itemField && event.target.tagName !== "SELECT") updateItem(event.target);
    else if (COST_FIELDS.includes(event.target.name) && event.target.tagName !== "SELECT") updateHeader(event.target.name);
  });
  form.addEventListener("focusin", ({target}) => {
    if (editable && !target.readOnly && target.dataset.exactDecimal != null && target.value !== target.dataset.exactDecimal) {
      target.value = target.dataset.exactDecimal;
      target.select();
    }
  });
  form.addEventListener("focusout", ({target}) => {
    if (!target.readOnly && target.dataset.exactDecimal != null && target.validity.valid) setCostInput(target, target.dataset.exactDecimal);
  });
  const commitCategory = input => {
    if (!categories.commit(input)) {
      status.textContent = "请核对成本类别";
      form.querySelectorAll("[data-costing-total], [data-line-total]").forEach(node => { node.textContent = "待核对类别"; });
      return false;
    }
    const item = record.items[input.dataset.itemIndex];
    if (input.dataset.categoryEdited) {
      weights.reclassify(item);
      scheduleCalculation();
      delete input.dataset.categoryEdited;
    }
    return true;
  };
  const categoryPicker = editable ? attachCategoryPicker(tbody, categories.candidates, (input, name) => {
    if (saving) return;
    input.value = name;
    updateItem(input);
    commitCategory(input);
  }) : null;
  tbody.addEventListener("focusout", (event) => {
    const target = event.target;
    if (editable && !saving && target.dataset.itemField === "category") commitCategory(target);
    if (editable && target.dataset.itemField === "product_code") {
      const item = record.items[Number(target.dataset.itemIndex)];
      if (item) weights.resolve(item);
    }
  });
  tbody.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || !editable || saving || event.key !== "Enter" || event.isComposing || event.keyCode === 229 ||
        event.altKey || event.ctrlKey || event.metaKey) return;
    const control = event.target;
    const row = control.closest("tr");
    if (!control.matches("input[data-item-field], select[data-item-field]") || !row?.hasAttribute("data-costing-row")) return;
    event.preventDefault();
    if (control.dataset.itemField === "category" && !commitCategory(control)) return;
    if (control.dataset.itemField === "product_code") weights.resolve(record.items[Number(control.dataset.itemIndex)]);
    const column = control.closest("td").dataset.col;
    const sibling = event.shiftKey ? "previousElementSibling" : "nextElementSibling";
    for (let next = row[sibling]; next; next = next[sibling]) {
      if (!next.hasAttribute("data-costing-row")) continue;
      const field = next.querySelector(`td[data-col="${column}"] [data-item-field]:enabled`);
      if (field) {
        field.focus();
        if (field instanceof HTMLInputElement) field.select();
        break;
      }
    }
  });
  form.addEventListener("change", (event) => {
    if (!editable || saving || event.target.tagName !== "SELECT") return;
    if (event.target.hasAttribute("data-costing-reference")) {
      const index = Number(event.target.dataset.costingReference);
      const item = record.items[index];
      if (event.target.value === "") return;
      const options = item.mode === "package" ? references.cartons : references.rates;
      const chosen = options?.[Number(event.target.value)];
      if (!chosen) return;
      event.target.value = "";
      const before = {...item};
      if (!applyCostReference(item, chosen, (message) => window.confirm(message), savedOrSelectedAttributes.has(item), categories)) return;
      const row = tbody.querySelector(`[data-costing-row="${index}"]`);
      updateRemoveLabel(row, index, item.name);
      for (const section of [row, row.nextElementSibling]) {
        section.querySelectorAll("input[data-item-field], select[data-item-field]").forEach((input) => {
          setCostInput(input, item[input.dataset.itemField]);
        });
      }
      if (before.category !== item.category) {
        commitCategory(row.querySelector('[data-item-field="category"]'));
      }
      scheduleCalculation();
    } else if (event.target.dataset.itemField) updateItem(event.target);
    else if (COST_FIELDS.includes(event.target.name)) updateHeader(event.target.name);
  });
  form.addEventListener("click", (event) => {
    if (!editable || saving) return;
    const button = event.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-release-source")) {
      const index = Number(button.dataset.releaseSource);
      const item = record.items[index];
      if (!item?.cost_source || !confirmRelease(item)) return;
      const row = tbody.querySelector(`[data-costing-row="${index}"]`);
      row.nextElementSibling.remove();
      const replacement = renderRow(item, index);
      row.replaceWith(replacement);
      replacement.querySelector('td[data-col="price"] input').focus();
      scheduleCalculation();
    } else if (button.hasAttribute("data-costing-insert")) {
      const index = Number(button.dataset.costingInsert) + 1;
      record.items.splice(index, 0, blankCostItem());
      if (deleted && index < deleted.index) deleted.index += 1;
      refreshRows(index);
    } else if (button.hasAttribute("data-costing-template")) {
      record.items.push(...createCostTemplate(references.templates[values().kind])); renderItems(); scheduleCalculation();
    } else if (button.hasAttribute("data-costing-remove")) {
      const index = Number(button.dataset.costingRemove);
      const item = record.items[index];
      weights.removed(item);
      deleted = {index, item: record.items.splice(index, 1)[0]};
      form.querySelector("[data-costing-undo]").hidden = false;
      refreshRows(Math.min(index, record.items.length - 1));
    } else if (button.hasAttribute("data-costing-undo") && deleted) {
      const {index, item} = deleted;
      record.items.splice(index, 0, item);
      deleted = null;
      button.hidden = true;
      refreshRows(index);
      weights.resolve(item);
    } else if (button.hasAttribute("data-costing-reviewed")) {
      const index = Number(button.dataset.costingReviewed);
      record.items[index].review_note = "";
      button.remove();
      scheduleCalculation();
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!editable || saving) return;
    const destination = event.submitter?.hasAttribute("data-costing-leave-save") ? leaveTo : null;
    categoryPicker?.close();
    if (closePartPicker) closePartPicker();
    for (const input of tbody.querySelectorAll('[data-item-field="category"]')) {
      if (!commitCategory(input)) {
        input.focus();
        input.select();
        return;
      }
    }
    const blocked = weights.unresolved();
    if (blocked) {
      const index = record.items.indexOf(blocked);
      const column = tbody.querySelector(`[data-costing-row="${index}"] [data-weight-lookup]`);
      column?.scrollIntoView({block: "center", inline: "nearest"});
      showError(`第 ${index + 1} 项请先完成取重或确认手填重量，再保存。`);
      return;
    }
    const body = payload();
    if (!gate.canSave(body)) {
      showError("请等最新核算结果显示后，再点保存。");
      return;
    }
    if (needsCartonPreview) {
      invalidateCalculation();
      await preview();
      if (!needsCartonPreview && gate.canSave(body) && !saving) {
        status.textContent = "已重新计算纸箱分摊，请核对后保存。";
      }
      return;
    }
    saving = true;
    showError("");
    status.textContent = "正在保存…";
    const controls = [...form.querySelectorAll("input, select, textarea, button")].filter((control) => !control.disabled);
    controls.forEach((control) => { control.disabled = true; });
    try {
      validateSources();
      const result = await post(form.action, body);
      dirty = false;
      reloadOnRestore = true;
      status.textContent = "已保存";
      if (destination) {
        window.location.assign(destination);
        return;
      }
      const url = new URL(result.url || `/costs/${encodeURIComponent(result.record.id)}`, window.location.origin);
      if (url.origin !== window.location.origin || !url.pathname.startsWith("/costs/")) throw new Error("保存成功，请返回成本列表查看。");
      window.location.assign(url.href);
    } catch (error) {
      // A successful post stays locked while the browser loads the next page.
      saving = false; controls.forEach((control) => { control.disabled = false; });
      showError(error.message, true); status.textContent = "保存未完成";
    }
  });
  window.addEventListener("beforeunload", (event) => { if (hasUnsavedChanges()) { event.preventDefault(); event.returnValue = ""; } });
  renderItems(); updateTotals(record);
  gate.displayed(gate.current(), gate.key(payload()));
  // Header inputs must not change before the first snapshot and event handlers exist.
  form.removeAttribute("inert");
};

if (typeof document !== "undefined" && document.body?.dataset.page === "costing.edit") {
  const form = document.querySelector("[data-costing-form]");
  if (form) initializeCostEditor(form);
}
