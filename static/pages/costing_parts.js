import { setupDataGridControls } from "../components/data_grid_controls.js?v=20261105-1";
import { setupDirectoryForm, refreshDirectoryColumn } from "./costing_part_directory.js";
import { setupPartCategory } from "./costing_part_category.js";
import { setupSupplierFields, setupSupplierManagement, shanghaiDate } from "./costing_part_suppliers.js";

// Preview the same four-decimal quotient as the saved quote, without binary rounding.
function pricePerKg(price, grams) {
  const scaled = value => {
    if (!/^\d{0,8}(\.\d{0,4})?$/.test(value) || !value) return null;
    const [whole, fraction = ""] = value.split(".");
    return BigInt(whole + fraction.padEnd(4, "0"));
  };
  const amount = scaled(price);
  const weight = scaled(grams);
  if (amount === null || !weight) return "—";
  const result = (amount * 1000n * 10000n + weight / 2n) / weight;
  return String(result / 10000n) + "." + String(result % 10000n).padStart(4, "0");
}

async function requestData(url, options = {}) {
  let response, result;
  try {
    response = await fetch(url, {
      credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(20000),
      headers: {Accept: "application/json", ...options.headers}, method: options.method, body: options.body,
    });
    result = await response.json();
  } catch {
    throw new Error("未收到有效响应，请检查连接和登录状态后重试。");
  }
  if (!response.ok || !result?.ok) {
    const error = result?.error;
    const message = typeof error === "string" ? error : error?.message || result?.message;
    throw Object.assign(new Error(message || "操作失败，请重新核对。"), {field: result?.field, similar: result?.similar});
  }
  return result;
}

function postData(form, payload, action = form.action) {
  return requestData(action, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-CSRF-Token": form.elements.namedItem("csrf_token").value},
    body: JSON.stringify(payload),
  });
}

function setupCategoryDialog() {
  const dialog = document.querySelector("[data-category-dialog]");
  if (!dialog) return;
  const form = dialog.querySelector("form");
  const title = dialog.querySelector("[data-category-title]");
  const list = dialog.querySelector("[data-category-list]");
  const edit = setupDirectoryForm(dialog, "category", postData, (result, current, deleted) => {
    dialog.close();
    if (current && !deleted) refreshDirectoryColumn("category", current.name, result.category);
    else window.location.reload();
  });

  function show(record) {
    list.hidden = Boolean(record);
    title.textContent = record ? "修改类别「" + record.name + "」" : "类别管理";
    edit(record, record ? "保存改名" : "新增类别");
  }

  document.querySelector("[data-category-manage]").addEventListener("click", () => {
    dialog.showModal();
    show(null);
  });
  list.addEventListener("click", event => {
    const button = event.target.closest("[data-category-edit]");
    if (button) show(JSON.parse(button.dataset.categoryEdit));
  });
  form.querySelector("[data-category-cancel]").addEventListener("click", () => {
    if (list.hidden) show(null);
    else dialog.close();
  });
}

function setupPartDialog(table) {
  const dialog = document.querySelector("[data-part-dialog]");
  const form = dialog.querySelector("form");
  const field = name => form.elements.namedItem(name);
  const loading = dialog.querySelector("[data-part-loading]");
  const error = dialog.querySelector("[data-part-error]");
  const priceFields = form.querySelector("[data-price-fields]");
  const toggle = form.querySelector("[data-price-toggle]");
  const save = form.querySelector("[data-part-save]");
  const preferred = field("supplier");
  const directory = setupSupplierManagement(requestData, postData);
  const suppliers = save ? setupSupplierFields(form, directory) : null;
  const keys = ["code", "category", "name", "spec", "material", "finish", "weight_g"];
  const category = field("category");
  const categoryPicker = save ? setupPartCategory(category) : null;
  let part;
  let saving = false;
  let revision = 0;

  function preview() {
    const price = pricePerKg(field("unit_price").value, field("weight_g").value);
    form.querySelector("[data-price-preview]").textContent = "折合单价　" + price + " 元/kg";
  }

  function togglePrice(show) {
    priceFields.disabled = priceFields.hidden = !show;
    toggle.textContent = show ? "取消新增报价" : "新增报价";
    toggle.setAttribute("aria-expanded", String(show));
    const first = !part?.supplier_id;
    preferred.disabled = first;
    field("preferred").checked = show && first;
    field("preferred").disabled = first;
    suppliers.resetPrice(show);
    field("unit_price").value = "";
    const date = field("effective_date");
    date.max = shanghaiDate();
    date.value = show ? date.max : "";
    if (show) {
      field("price_supplier").focus();
      field("price_supplier").select();
    }
    preview();
  }

  function showHistory(prices) {
    const body = form.querySelector("[data-price-table] tbody");
    body.replaceChildren();
    form.querySelector("[data-price-table]").hidden = !prices.length;
    form.querySelector("[data-no-prices]").hidden = Boolean(prices.length);
    for (const row of prices) {
      const tr = body.insertRow();
      const supplier = tr.insertCell();
      supplier.textContent = row.supplier;
      if (row.quoted_supplier && row.quoted_supplier !== row.supplier) {
        const original = document.createElement("small");
        original.className = "muted-text";
        original.textContent = "报价时为「" + row.quoted_supplier + "」";
        supplier.append(original);
      }
      for (const value of [row.unit_price, row.effective_date, row.weight_g, row.kg_price]) {
        tr.insertCell().textContent = value || "—";
      }
      const status = document.createElement("span");
      status.className = "linear-status " + (row.current ? "active" : "inactive");
      status.textContent = row.current ? "当前" : "历史";
      tr.insertCell().append(status);
      tr.insertCell().textContent = row.actor || "—";
    }
  }

  function populate(companies) {
    form.reset();
    form.querySelector("[aria-invalid]")?.removeAttribute("aria-invalid");
    for (const key of keys) field(key).value = part?.[key] || "";
    categoryPicker?.reset();
    field("code").readOnly = Boolean(part);
    const prices = part?.prices || [];
    showHistory(prices);
    if (save) {
      suppliers.reset(part, companies);
      togglePrice(false);
    } else preferred.value = part?.supplier || "";
    form.hidden = false;
    if (save) field(part ? "name" : "code").focus();
  }

  async function open(url) {
    const ticket = ++revision;
    dialog.querySelector("[data-part-title]").textContent = url ? "零件资料" : "新增零件";
    error.hidden = form.hidden = true;
    loading.hidden = false;
    dialog.showModal();
    try {
      const data = url ? (await requestData(url)).part : null;
      const companies = directory ? await directory.read() : save ? (await requestData(form.dataset.choices)).suppliers : [];
      if (ticket !== revision || !dialog.open) return;
      part = data;
      populate(companies);
    } catch (failure) {
      if (ticket !== revision) return;
      error.textContent = failure.message;
      error.hidden = false;
    } finally {
      if (ticket === revision) loading.hidden = true;
    }
  }

  table.addEventListener("click", event => {
    const button = event.target.closest("[data-part-detail]");
    if (button) open(button.dataset.partDetail);
  });
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.querySelectorAll("[data-part-close]").forEach(button => {
    button.addEventListener("click", () => { if (!saving) dialog.close(); });
  });
  if (!save) return;
  field("name").addEventListener("input", event => {
    if (!part) categoryPicker.suggest(event.target.value.trim());
  });
  document.querySelector("[data-part-new]").addEventListener("click", () => open());
  toggle.addEventListener("click", () => togglePrice(priceFields.hidden));
  field("preferred").addEventListener("change", event => { preferred.disabled = event.target.checked; });
  form.addEventListener("input", () => {
    if (!priceFields.hidden) preview();
    error.hidden = true;
    form.querySelector("[aria-invalid]")?.removeAttribute("aria-invalid");
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || form.hidden) return;
    if (!categoryPicker.validate()) return;
    const payload = Object.fromEntries(keys.map(key => [key, field(key).value.trim()]));
    payload.category_id = categoryPicker.selectedId();
    if (part) Object.assign(payload, {id: part.id, version: part.version});
    if (!priceFields.hidden) {
      payload.price = {
        unit_price: field("unit_price").value,
        effective_date: field("effective_date").value,
      };
    }
    if (!suppliers.apply(payload)) return;
    saving = form.inert = save.disabled = true;
    save.textContent = "保存中…";
    error.hidden = true;
    try {
      await postData(form, payload);
      dialog.close();
      window.location.reload();
    } catch (failure) {
      saving = form.inert = save.disabled = false;
      save.textContent = "保存零件";
      error.textContent = failure.message;
      error.hidden = false;
      const key = {weight: "weight_g", supplier_id: "supplier", "price.supplier_id": "price_supplier",
        price_supplier_id: "price_supplier"}[failure.field] || failure.field;
      const invalid = key && field(key);
      if (invalid) {
        invalid.setAttribute("aria-invalid", "true");
        invalid.focus();
      }
      error.scrollIntoView({block: "nearest"});
    }
  });
}

if (document.body.dataset.page === "costing.parts") {
  const table = document.querySelector(".costing-parts-table");
  const columns = Array.from(table.tHead.rows[0].cells, cell => cell.dataset.col);
  setupDataGridControls(table, {
    columns, storagePrefix: "bld.costing-parts", resultsHash: "costing-parts-results",
    resetFilterParams: ["sort", ...columns.map(key => "cf_" + key)],
  });
  setupPartDialog(table);
  setupCategoryDialog();
}
