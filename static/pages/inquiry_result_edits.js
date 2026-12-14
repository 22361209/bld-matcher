import { setupInquiryResultOptions } from "./inquiry_result_options.js?v=20261214-1";
import { formatCatalogPrice } from "./inquiry_result_rules.js?v=20261214-1";

const send = async (form, data) => {
  const body = new FormData(form);
  Object.entries(data).forEach(([key, value]) => body.set(key, value));
  const response = await fetch(form.action, {
    method: "POST", body, headers: { Accept: "application/json", "X-Requested-With": "fetch" },
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) throw new Error(payload?.error || "请求失败，请重试。");
  return payload;
};

const refreshCounts = (root) => {
  const rows = [...root.querySelectorAll("[data-inquiry-result-row]")];
  const matched = rows.filter(row => row.dataset.defaultBld && row.dataset.cleared !== "1").length;
  root.querySelector("[data-inquiry-counts]").textContent =
    `共 ${rows.length} 行，命中 ${matched} 行，未找到 ${rows.length - matched} 行。`;
  root.querySelector("[data-inquiry-total]").textContent = `${rows.length} 条`;
  const range = root.querySelector(".data-grid-summary strong");
  if (range) {
    range.textContent = `1–${rows.length}`;
    range.nextElementSibling.textContent = ` / ${rows.length}`;
  }
};

const bindQueryDialog = (root, dialog, adjustments, bindPicker) => {
  const form = dialog.querySelector("form");
  const field = form.elements.query;
  const error = form.querySelector("[role=alert]");
  const submit = form.querySelector("[type=submit]");
  let row;
  root.addEventListener("click", (event) => {
    const button = event.target.closest("[data-edit-query], [data-use-fragment]");
    if (!button) return;
    row = button.closest("tr");
    error.textContent = "";
    field.value = button.hasAttribute("data-use-fragment") ? row.dataset.defaultBld : row.dataset.query;
    dialog.showModal();
    field.focus();
  });
  form.querySelector("[data-original-query]").onclick = () => {
    field.value = row.dataset.originalQuery ?? row.dataset.query;
    field.focus();
  };
  form.querySelectorAll("[data-separator]").forEach(button => {
    button.onclick = () => {
      field.value = field.value.split("\n").map(line => line.trim().replace(/[ \t\u3000\u00a0]+/g, button.dataset.separator)).join("\n");
      field.focus();
    };
  });
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    error.textContent = "";
    const target = row;
    const key = target.dataset.sourceKey;
    try {
      const { html } = await send(form, { key, row: target.dataset.rowNumber });
      if (!dialog.open || target !== row) return;
      const holder = document.createElement("tbody");
      holder.innerHTML = html;
      const result = holder.querySelector("tr");
      if (!result || result.dataset.sourceKey !== key) throw new Error("无法识别匹配结果。");
      const original = target.dataset.originalQuery ?? target.dataset.query;
      // Preserve the source cells, user column order and existing grid row identity.
      for (const cell of [...result.cells]) {
        if (cell.dataset.col === "row") continue;
        target.querySelector(`[data-col="${cell.dataset.col}"]`).replaceWith(cell);
      }
      for (const name of ["conflictCandidates", "variantOptions", "adjustmentAllowed", "cleared"]) {
        delete target.dataset[name];
      }
      // Even an unmatched correction must be carried through to Excel.
      Object.assign(target.dataset, result.dataset, {
        originalQuery: original, corrected: "1", adjustmentKey: key,
      });
      root.querySelectorAll("[data-inquiry-result-row]").forEach(other => {
        if (other !== target && other.dataset.sourceKey === key) other.remove();
      });
      adjustments.bind(target);
      bindPicker(target.querySelector("[data-inquiry-bld-input]"));
      setupInquiryResultOptions(target, adjustments);
      refreshCounts(root);
      dialog.close();
      target.querySelector("[data-edit-query]").focus();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  };
  dialog.addEventListener("cancel", event => { if (submit.disabled) event.preventDefault(); });
  form.querySelector("[data-dismiss]").onclick = () => { if (!submit.disabled) dialog.close(); };
};

const money = price => price == null ? "未填写" : `¥${formatCatalogPrice(price)}`;

const syncCatalogPrices = (root, result, adjustments) => {
  const models = new Set(result.models.map(model => model.toUpperCase()));
  const affected = model => models.has(model?.toUpperCase());
  root.querySelectorAll("[data-inquiry-result-row]").forEach(row => {
    for (const key of ["conflictCandidates", "variantOptions"]) {
      if (!row.dataset[key]) continue;
      const options = JSON.parse(row.dataset[key]);
      options.forEach(option => { if (affected(option.bld_no)) option.price_cny = result.price; });
      row.dataset[key] = JSON.stringify(options);
    }
    if (affected(row.dataset.defaultBld)) row.dataset.defaultPrice = String(result.price);
    if (!affected(row.dataset.currentBld)) return;
    const input = row.querySelector("[data-inquiry-tax-price]");
    if (!input) return;
    row.dataset.catalogPrice = String(result.price);
    if (row.dataset.priceTouched !== "1") input.value = formatCatalogPrice(result.price);
    adjustments.updatePrice(row);
  });
};

const bindPriceDialog = (root, dialog, adjustments) => {
  const form = dialog.querySelector("form");
  const paired = form.elements.paired;
  const submit = form.querySelector("[type=submit]");
  const dismiss = form.querySelector("[data-dismiss]");
  const table = form.querySelector("tbody");
  const warning = form.querySelector("[data-price-difference]");
  const error = form.querySelector("[role=alert]");
  let token, row, request = 0;
  const show = async (target) => {
    const price = adjustments.current(target).tax_price;
    if (price === undefined || target.dataset.bldConfirmed !== "1" || dialog.open) return;
    const sequence = ++request;
    row = target;
    token = null;
    table.replaceChildren();
    warning.hidden = paired.parentElement.hidden = submit.disabled = true;
    error.textContent = "正在读取目录价格…";
    dialog.showModal();
    try {
      const data = await send(form, { action: "preview", bld_no: row.dataset.currentBld, price });
      if (!dialog.open || sequence !== request) return;
      error.textContent = "";
      token = data.token;
      paired.checked = data.rows.length === 2;
      paired.parentElement.hidden = !paired.checked;
      warning.hidden = !paired.checked || data.rows[0].price === data.rows[1].price;
      for (const item of data.rows) {
        const tr = table.insertRow();
        for (const value of [item.bld_no, money(item.price), money(data.price)]) tr.insertCell().textContent = value;
      }
      paired.onchange = () => {
        table.rows[1].cells[2].textContent = paired.checked ? money(data.price) : "保持原价";
      };
      submit.disabled = false;
    } catch (err) {
      if (sequence === request) error.textContent = err.message;
    }
  };
  dismiss.onclick = () => dialog.close();
  dialog.addEventListener("cancel", event => { if (dismiss.disabled) event.preventDefault(); });
  form.onsubmit = async event => {
    event.preventDefault();
    if (!token || submit.disabled) return;
    dismiss.disabled = submit.disabled = true;
    error.textContent = "正在保存…";
    try {
      const result = await send(form, { action: "confirm", token, paired: paired.checked ? "1" : "0" });
      syncCatalogPrices(root, result, adjustments);
      const status = row.querySelector("[data-price-saved]");
      status.dataset.model = row.dataset.currentBld;
      status.textContent = result.models.length === 2 ? "左右目录价已更新" : "目录价已更新";
      dialog.close();
    } catch (err) {
      error.textContent = err.message;
    } finally {
      dismiss.disabled = false;
    }
  };
  root.addEventListener("change", event => {
    if (event.target.matches("[data-inquiry-tax-price]")) show(event.target.closest("tr"));
  });
  root.addEventListener("click", event => {
    const button = event.target.closest("[data-set-catalog-price]");
    if (button) show(button.closest("tr"));
  });
};

export const setupInquiryEdits = (root, adjustments, bindPicker) => {
  const query = root.querySelector("[data-query-dialog]");
  if (!query) return;
  bindQueryDialog(root, query, adjustments, bindPicker);
  const price = root.querySelector("[data-price-dialog]");
  if (price) bindPriceDialog(root, price, adjustments);
  root.addEventListener("inquiry-counts-changed", () => refreshCounts(root));
};
