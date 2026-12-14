import { renderInquiryProductImage } from "./inquiry_result_images.js?v=20260808-1";
import {
  formatCatalogPrice,
  inquiryProductDisplay,
  inquiryTargetAdjustment,
  validateInquiryPrice,
} from "./inquiry_result_rules.js?v=20261214-1";

export const parseInquiryRowOptions = (row, key) => {
  try {
    const parsed = JSON.parse(row?.dataset?.[key] || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
};

export const findInquiryOption = (options, bldNo) => {
  const target = String(bldNo || "").trim().toUpperCase();
  if (!target) return null;
  return (Array.isArray(options) ? options : []).find(
    (option) => String(option?.bld_no || "").trim().toUpperCase() === target,
  ) || null;
};

export const applyInquiryRowProduct = (row, product, adjustments, { bldInput = null } = {}) => {
  const display = inquiryProductDisplay(product);
  if (!display.bldNo) return false;
  const adjustment = adjustments.current(row);
  delete adjustment.clear_match;
  delete row.dataset.cleared;
  const targetBldNo = inquiryTargetAdjustment(display.bldNo, row.dataset.defaultBld);
  if (targetBldNo) adjustment.target_bld_no = targetBldNo;
  else delete adjustment.target_bld_no;
  delete adjustment.tax_price;
  adjustments.persist(row, adjustment);

  row.dataset.currentBld = display.bldNo;
  row.dataset.bldConfirmed = "1";
  if (bldInput instanceof HTMLInputElement) {
    bldInput.value = display.bldNo;
    adjustments.setBldError(bldInput, adjustments.bldState(row, bldInput), { reveal: false });
  }
  const variantSelect = row.querySelector("[data-inquiry-variant-select]");
  if (variantSelect instanceof HTMLSelectElement) {
    const available = Array.from(variantSelect.options).some((option) => option.value === display.bldNo);
    variantSelect.value = available ? display.bldNo : "";
  } else {
    const status = row.querySelector("[data-col='status']");
    if (status) status.textContent = product.product_status || "";
  }
  renderInquiryProductImage(row, product.image_gallery);
  const catalogPrice = product.price_cny ?? "";
  row.dataset.catalogPrice = String(catalogPrice);
  row.dataset.priceTouched = "0";
  const price = row.querySelector("[data-inquiry-tax-price]");
  if (price instanceof HTMLInputElement) {
    price.disabled = false;
    price.value = catalogPrice === "" ? "" : formatCatalogPrice(catalogPrice);
    adjustments.setPriceError(
      price,
      validateInquiryPrice(price.value, { allowBlank: true }),
      { reveal: false },
    );
  } else if (row.dataset.adjustmentAllowed !== "1") {
    const priceCell = row.querySelector("[data-col='price']");
    if (priceCell) priceCell.textContent = catalogPrice === "" ? "" : `¥${formatCatalogPrice(catalogPrice)}`;
  }
  adjustments.setRowState(row);
  return true;
};

export const resetInquirySelection = (row, adjustments, cleared) => {
  const adjustment = cleared ? { clear_match: true } : {};
  adjustments.persist(row, adjustment);
  row.dataset.cleared = cleared ? "1" : "0";
  row.dataset.currentBld = "";
  row.dataset.bldConfirmed = "1";
  const input = row.querySelector("[data-inquiry-bld-input]");
  if (input) {
    input.value = "";
    adjustments.setBldError(input, adjustments.bldState(row, input), { reveal: false });
  }
  const variant = row.querySelector("[data-inquiry-variant-select]");
  if (variant) variant.value = "";
  else row.querySelector("[data-col='status']").textContent = "";
  renderInquiryProductImage(row, []);
  row.dataset.catalogPrice = "";
  row.dataset.priceTouched = "0";
  const price = row.querySelector("[data-inquiry-tax-price]");
  if (price) {
    price.disabled = true;
    price.value = "";
    adjustments.setPriceError(price, { valid: true });
  }
  adjustments.setRowState(row);
};

const setupConflictSelect = (select, adjustments) => {
  const row = select.closest("[data-inquiry-result-row]");
  if (!(row instanceof HTMLTableRowElement)) return;
  select.addEventListener("change", () => {
    const option = findInquiryOption(parseInquiryRowOptions(row, "conflictCandidates"), select.value);
    if (option) applyInquiryRowProduct(row, option, adjustments);
    else resetInquirySelection(row, adjustments, select.value === "__clear__");
  });
  row.querySelector("[data-reset-inquiry-product]")?.addEventListener("click", () => {
    select.value = "";
    resetInquirySelection(row, adjustments, false);
    select.focus();
  });
};

const setupVariantSelect = (select, adjustments) => {
  const row = select.closest("[data-inquiry-result-row]");
  if (!(row instanceof HTMLTableRowElement)) return;
  select.addEventListener("change", () => {
    const option = findInquiryOption(parseInquiryRowOptions(row, "variantOptions"), select.value);
    if (!option) return;
    applyInquiryRowProduct(row, option, adjustments, {
      bldInput: row.querySelector("[data-inquiry-bld-input]"),
    });
  });
};

export const setupInquiryResultOptions = (root, adjustments) => {
  root.querySelectorAll("[data-inquiry-conflict-select]").forEach((select) => {
    if (select instanceof HTMLSelectElement) setupConflictSelect(select, adjustments);
  });
  root.querySelectorAll("[data-inquiry-variant-select]").forEach((select) => {
    if (select instanceof HTMLSelectElement) setupVariantSelect(select, adjustments);
  });
};
