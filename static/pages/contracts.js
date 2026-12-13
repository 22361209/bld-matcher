import { attachmentFilename } from "../components/excel_save.js?v=20261213-1";

const maxCents = 99_999_999_999_999_999n;
const powerOfTen = (places) => 10n ** BigInt(places);
const invalidGrouping = text => text.includes(",") && !/^\+?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:e[+-]?\d+)?$/i.test(text);
const decimalError = (text, fallback) => invalidGrouping(text.trim())
  ? "逗号只能用于千分位，小数请用英文句点，例如 1,234.56。"
  : fallback;

// Parse the entered decimal directly. A binary float can move a half cent below the rounding threshold.
const parseDecimal = (text) => {
  if (invalidGrouping(text)) return null;
  const match = /^\+?(\d+(?:\.\d*)?|\.\d+)(?:e([+-]?\d+))?$/i.exec(text.replaceAll(",", ""));
  if (!match) return null;
  const [whole, fraction = ""] = match[1].split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return { units: 0n, scale: 0 };
  let scale = fraction.length - Number(match[2] ?? 0);
  if (digits.length - scale > 13) return null;
  const trimmed = digits.replace(/0+$/, "");
  scale -= digits.length - trimmed.length;
  if (scale > 1000) return null;
  return { units: BigInt(trimmed) * powerOfTen(Math.max(0, -scale)), scale: Math.max(0, scale) };
};

const formatDecimal = ({ units, scale }) => {
  if (!scale) return String(units);
  const digits = String(units).padStart(scale + 1, "0");
  return (digits.slice(0, -scale) + "." + digits.slice(-scale)).replace(/0+$/, "").replace(/\.$/, "");
};

const formatMoney = (cents) => (
  (cents / 100n).toLocaleString("zh-CN") + "." + String(cents % 100n).padStart(2, "0")
);

const rmbUpper = (totalCents) => {
  const digits = "零壹贰叁肆伍陆柒捌玖";
  const units = ["", "拾", "佰", "仟"];
  const sections = ["", "万", "亿", "兆"];
  let yuan = Number(totalCents / 100n);
  const fraction = Number(totalCents % 100n);

  const sectionToUpper = (section) => {
    let result = "";
    let zeroPending = false;
    for (let index = 0; index < 4; index += 1) {
      const digit = section % 10;
      if (digit) {
        if (zeroPending) {
          result = digits[0] + result;
          zeroPending = false;
        }
        result = digits[digit] + units[index] + result;
      } else if (result) {
        zeroPending = true;
      }
      section = Math.floor(section / 10);
    }
    return result;
  };

  let yuanText = "零元";
  if (yuan > 0) {
    const parts = [];
    let sectionIndex = 0;
    let zeroPending = false;
    while (yuan > 0) {
      const section = yuan % 10000;
      if (section) {
        const separator = zeroPending ? digits[0] : "";
        parts.push(sectionToUpper(section) + sections[sectionIndex] + separator);
        zeroPending = section < 1000;
      } else if (parts.length) {
        zeroPending = true;
      }
      yuan = Math.floor(yuan / 10000);
      sectionIndex += 1;
    }
    yuanText = parts.reverse().join("") + "元";
  }

  if (!fraction) return `${yuanText}整`;
  const jiao = Math.floor(fraction / 10);
  const fen = fraction % 10;
  let fractionText = "";
  if (jiao) {
    fractionText += `${digits[jiao]}角`;
  } else if (totalCents >= 100n) {
    fractionText += digits[0];
  }
  if (fen) {
    fractionText += `${digits[fen]}分`;
  }
  return yuanText + fractionText;
};

export function contractPreview(entries, currency = "CNY") {
  let totalCents = 0n;
  const totalQuantity = { units: 0n, scale: 0 };
  let invalid = false;
  const lines = entries.map(({ quantity, unitPrice }) => {
    const count = parseDecimal(quantity.trim());
    const price = parseDecimal(unitPrice.trim());
    const line = { amount: "", unitPrice, priceError: "", quantityError: "" };
    if (quantity.trim() && !count?.units) line.quantityError = decimalError(quantity, "数量须为大于 0 的有效数字。");
    if (unitPrice.trim() && !price) line.priceError = decimalError(unitPrice, "单价须为非负的有效数字。");
    if (price) {
      if (price.scale > 4) line.priceError = "单价最多保留 4 位小数。";
      else line.unitPrice = formatDecimal(price);
    }
    if (line.quantityError || line.priceError) {
      invalid = true;
      return line;
    }
    if (!count || !price) return line;
    const divisor = powerOfTen(count.scale + price.scale);
    const numerator = count.units * price.units * 100n;
    const cents = (numerator + divisor / 2n) / divisor;
    if (numerator > maxCents * divisor || totalCents + cents > maxCents) {
      line.quantityError = numerator > maxCents * divisor ? "行金额数值过大。" : "合同合计金额数值过大。";
      invalid = true;
      return line;
    }
    line.amount = formatMoney(cents);
    totalCents += cents;
    const scale = Math.max(count.scale, totalQuantity.scale);
    totalQuantity.units = totalQuantity.units * powerOfTen(scale - totalQuantity.scale)
      + count.units * powerOfTen(scale - count.scale);
    totalQuantity.scale = scale;
    return line;
  });
  return {
    lines,
    quantity: !invalid && totalQuantity.units ? formatDecimal(totalQuantity) : "",
    amount: invalid ? "" : formatMoney(totalCents),
    upper: !invalid && currency === "CNY" ? rmbUpper(totalCents) : "",
  };
}

export function setupContractProductLookup(body, { isSalesContract, syncRows }) {
  const productCache = new Map();
  const lookups = new WeakMap();
  const fields = [
    ["[data-purchase-oe]", "oe_no"],
    ["[data-purchase-name]", "product_name"],
    ["[data-purchase-models]", "models"],
  ];
  const code = (input) => input.value.trim().toUpperCase();
  const editableCode = (input) => input.matches?.("[data-purchase-bld]") && !input.readOnly;

  const invalidate = (input) => {
    const row = input.closest("tr");
    const previous = lookups.get(row);
    if (!previous || previous.code === code(input)) return;
    // Invalidate on input, even if the user types the same model again before blur.
    lookups.delete(row);
    for (const [selector] of fields) {
      const field = row.querySelector(selector);
      if (!previous.edited.has(field) && field.value === previous.filled.get(field)) field.value = "";
    }
    if (previous.autoPrice) {
      row.querySelector('[name="unit_price[]"]').value = "";
      syncRows();
    }
  };

  body.addEventListener("input", ({ target }) => {
    if (editableCode(target)) invalidate(target);
    const state = lookups.get(target.closest("tr"));
    if (!state) return;
    state.edited.add(target);
    if (target.name === "unit_price[]") state.autoPrice = false;
  });

  const lookup = async ({ target: input }) => {
    if (!editableCode(input)) return;
    invalidate(input);
    const row = input.closest("tr");
    const key = code(input);
    if (!key || !row || lookups.has(row)) return;
    const state = { code: key, autoPrice: false, edited: new Set(), filled: new Map() };
    lookups.set(row, state);
    try {
      let product = productCache.get(key);
      if (!product) {
        const response = await fetch(`/purchase-contracts/product-lookup?bld=${encodeURIComponent(input.value.trim())}`, {
          headers: { Accept: "application/json" },
        });
        if (!response.ok) return;
        product = await response.json();
      }
      if (lookups.get(row) !== state || code(input) !== key || !body.contains(input) || input.readOnly) return;
      if (!product.found) return;
      productCache.set(key, product);
      state.product = product;
      input.value = product.bld_no;
      state.code = code(input);
      for (const [selector, field] of fields) {
        const target = row.querySelector(selector);
        if (target.value.trim()) state.edited.add(target);
        if (!state.edited.has(target)) {
          target.value = (product[field] || "").replace(/\s*[\r\n]+\s*/g, " / ");
          state.filled.set(target, target.value);
        }
      }
      const price = row.querySelector('[name="unit_price[]"]');
      if (isSalesContract && !price.readOnly && !price.value && !state.edited.has(price) && product.price_cny != null) {
        price.value = String(product.price_cny);
        state.autoPrice = true;
        syncRows();
      }
    } catch (_error) {
      // 留在手动填写状态。
    } finally {
      if (!state.product && lookups.get(row) === state) lookups.delete(row);
    }
  };
  body.addEventListener("change", lookup);
  body.addEventListener("blur", lookup, true);
}

export async function downloadSalesContract(form) {
  // Keep the original controls and signed selection in place on any failure.
  const response = await fetch(form.action, {
    method: "POST", body: new URLSearchParams(new FormData(form)), headers: { Accept: "application/json" },
  });
  const filename = attachmentFilename(response);
  if (!filename || !/\.pdf$/i.test(filename) || !response.headers.get("Content-Type")?.startsWith("application/pdf")) {
    const result = await response.json().catch(() => null);
    throw new Error(result?.error || "未取得销售合同，请检查登录状态和合同记录。");
  }
  const link = document.createElement("a");
  link.href = URL.createObjectURL(await response.blob());
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(link.href), 60000);
}

const bindContractForm = (form) => {
  const body = form.querySelector("[data-purchase-rows]");
  const addButton = form.querySelector("[data-add-purchase-row]");
  if (!(body instanceof HTMLTableSectionElement) || !(addButton instanceof HTMLButtonElement)) return;
  const isSalesContract = form.dataset.contractKind === "sales";

  const totalQuantityCell = form.querySelector("[data-purchase-total-quantity]");
  const totalAmountCell = form.querySelector("[data-purchase-total-amount]");
  const totalSmallCell = form.querySelector("[data-purchase-total-small]");
  const totalUpperCell = form.querySelector("[data-purchase-total-upper]");
  const buyerNameInput = form.querySelector('[name="buyer_name"]');
  const supplierNameInput = form.querySelector('[name="supplier_name"]');
  const buyerSignName = form.querySelector("[data-buyer-sign-name]");
  const supplierSignName = form.querySelector("[data-supplier-sign-name]");
  const submitButton = form.querySelector("[data-purchase-submit-button]");
  const submitButtonText = submitButton instanceof HTMLButtonElement ? submitButton.textContent : "生成 PDF";
  const feedback = form.querySelector("[data-purchase-feedback]");
  const confirmModal = document.querySelector("[data-purchase-confirm-modal]");
  const confirmSubmitButton = confirmModal?.querySelector("[data-purchase-confirm-submit]");
  const confirmCancelButtons = confirmModal?.querySelectorAll("[data-purchase-confirm-cancel]");
  let confirmedSubmit = false;
  let generating = false;

  const setFeedback = (text) => {
    if (!(feedback instanceof HTMLElement)) return;
    feedback.textContent = text;
    feedback.hidden = false;
  };

  const openConfirm = () => {
    if (!(confirmModal instanceof HTMLElement)) return;
    confirmModal.classList.add("open");
    confirmModal.setAttribute("aria-hidden", "false");
    document.body.classList.add("modal-open");
    if (confirmSubmitButton instanceof HTMLElement) {
      confirmSubmitButton.focus();
    }
  };

  const closeConfirm = () => {
    if (!(confirmModal instanceof HTMLElement)) return;
    confirmModal.classList.remove("open");
    confirmModal.setAttribute("aria-hidden", "true");
    document.body.classList.remove("modal-open");
  };

  const syncRows = () => {
    const rows = Array.from(body.querySelectorAll("tr"));
    const preview = contractPreview(rows.map((row) => ({
      quantity: row.querySelector('[name="quantity[]"]').value,
      unitPrice: row.querySelector('[name="unit_price[]"]').value,
    })), form.querySelector('[name="currency"]')?.value);
    rows.forEach((row, index) => {
      const indexCell = row.querySelector("[data-purchase-index]");
      if (indexCell instanceof HTMLElement) {
        indexCell.textContent = String(index + 1);
      }
      ["product_code[]", "quantity[]", "unit_price[]"].forEach((name) => {
        const input = row.querySelector(`[name="${name}"]`);
        if (input instanceof HTMLInputElement) {
          input.required = index === 0;
        }
      });
      const { quantityError, priceError, unitPrice, amount } = preview.lines[index];
      const priceInput = row.querySelector('[name="unit_price[]"]');
      priceInput.setCustomValidity(priceError);
      if (priceInput !== document.activeElement) priceInput.value = unitPrice;
      row.querySelector('[name="quantity[]"]').setCustomValidity(quantityError);
      row.querySelector("[data-purchase-amount]").textContent = priceError || quantityError || amount;
    });
    if (totalQuantityCell instanceof HTMLElement) totalQuantityCell.textContent = preview.quantity;
    if (totalAmountCell instanceof HTMLElement) totalAmountCell.textContent = preview.quantity ? preview.amount : "";
    if (totalSmallCell instanceof HTMLElement) totalSmallCell.textContent = preview.amount;
    if (totalUpperCell instanceof HTMLElement) totalUpperCell.textContent = preview.upper;
  };

  const createRow = () => {
    const row = document.createElement("tr");
    row.innerHTML = [
      '<td class="purchase-row-index" data-purchase-index></td>',
      '<td><input name="product_code[]" data-purchase-bld></td>',
      isSalesContract ? '<td><input name="customer_code[]" data-customer-code></td>' : "",
      '<td><input name="oe_no[]" data-purchase-oe></td>',
      '<td><input name="product_name[]" data-purchase-name></td>',
      '<td><input name="models[]" data-purchase-models></td>',
      '<td><input name="quantity[]" inputmode="decimal"></td>',
      '<td><input name="unit_price[]" inputmode="decimal"></td>',
      '<td class="purchase-amount-cell" data-purchase-amount></td>',
      '<td><input name="item_note[]"></td>',
      '<td><input name="delivery_date[]"></td>',
      '<td><button class="link-button danger-link" type="button" data-remove-purchase-row>删除</button></td>',
    ].join("");
    return row;
  };

  setupContractProductLookup(body, { isSalesContract, syncRows });

  addButton.addEventListener("click", () => {
    const row = createRow();
    body.appendChild(row);
    syncRows();
    row.querySelector("input")?.focus();
  });

  body.addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest("[data-remove-purchase-row]") : null;
    if (!button) return;
    const row = button.closest("tr");
    row?.remove();
    if (!body.querySelector("tr")) {
      body.appendChild(createRow());
    }
    syncRows();
  });

  body.addEventListener("input", (event) => {
    const input = event.target;
    if (input instanceof HTMLInputElement && (input.name === "quantity[]" || input.name === "unit_price[]")) {
      syncRows();
    }
  });

  body.addEventListener("blur", (event) => {
    const input = event.target;
    if (input instanceof HTMLInputElement && input.name === "unit_price[]") syncRows();
  }, true);

  form.querySelectorAll(".paper-textarea").forEach((textarea) => {
    if (!(textarea instanceof HTMLTextAreaElement)) return;
    const fit = () => {
      textarea.style.height = "auto";
      textarea.style.height = `${textarea.scrollHeight}px`;
    };
    textarea.addEventListener("input", fit);
    fit();
  });

  if (buyerNameInput instanceof HTMLInputElement && buyerSignName instanceof HTMLElement) {
    const syncBuyerSignName = () => {
      buyerSignName.textContent = buyerNameInput.value;
    };
    buyerNameInput.addEventListener("input", syncBuyerSignName);
    syncBuyerSignName();
  }

  if (supplierNameInput instanceof HTMLInputElement && supplierSignName instanceof HTMLElement) {
    const syncSupplierSignName = () => {
      supplierSignName.textContent = supplierNameInput.value;
    };
    supplierNameInput.addEventListener("input", syncSupplierSignName);
    syncSupplierSignName();
  }

  confirmCancelButtons?.forEach((button) => {
    button.addEventListener("click", closeConfirm);
  });

  confirmSubmitButton?.addEventListener("click", () => {
    confirmedSubmit = true;
    closeConfirm();
    form.requestSubmit();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && confirmModal instanceof HTMLElement && confirmModal.classList.contains("open")) {
      closeConfirm();
    }
  });

  form.addEventListener("submit", async (event) => {
    if (generating) {
      event.preventDefault();
      return;
    }
    if (!confirmedSubmit) {
      event.preventDefault();
      if (form.reportValidity()) {
        openConfirm();
      }
      return;
    }
    if (submitButton instanceof HTMLButtonElement) {
      submitButton.disabled = true;
      submitButton.textContent = "正在生成...";
    }
    const reset = () => {
      generating = false;
      confirmedSubmit = false;
      if (submitButton instanceof HTMLButtonElement) {
        submitButton.disabled = false;
        submitButton.textContent = submitButtonText || "生成 PDF";
      }
    };
    if (!isSalesContract) {
      setFeedback("已确认生成 PDF，浏览器会开始下载。");
      window.setTimeout(reset, 6000);
      return;
    }
    event.preventDefault();
    generating = true;
    setFeedback("正在生成销售合同…");
    try {
      await downloadSalesContract(form);
      setFeedback("销售合同已生成，可在最近合同中查看。");
    } catch (error) {
      setFeedback(error instanceof TypeError ? "下载中断，请先核对最近合同。当前草稿已保留。" : error.message);
    } finally {
      reset();
    }
  });

  syncRows();
};

if (typeof document !== "undefined") {
  document.querySelectorAll("[data-purchase-contract-form]").forEach(bindContractForm);
}
