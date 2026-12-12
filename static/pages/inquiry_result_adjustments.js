import {
  formatCatalogPrice,
  inquiryBldSelectionState,
  inquiryPriceAdjustment,
  validateInquiryPrice,
} from "./inquiry_result_rules.js?v=20261213-3";

export const setupInquiryAdjustments = (root) => {
  const adjustments = new Map();
  const adjustmentFields = root.querySelectorAll("[data-inquiry-adjustments-field]");

  const sync = () => {
    const payload = JSON.stringify(Object.fromEntries(adjustments));
    adjustmentFields.forEach((field) => {
      if (field instanceof HTMLInputElement) field.value = payload;
    });
  };

  const current = (row) => ({ ...(adjustments.get(row.dataset.adjustmentKey) || {}) });

  const persist = (row, adjustment) => {
    const key = row.dataset.adjustmentKey;
    if (!key) return;
    if (row.dataset.corrected === "1") adjustment.query = row.dataset.query;
    if (adjustment.query || adjustment.clear_match || adjustment.target_bld_no || adjustment.tax_price !== undefined) {
      adjustment.expected_bld_no = row.dataset.defaultBld || "";
      adjustments.set(key, adjustment);
    } else {
      adjustments.delete(key);
    }
  };

  const remove = (row) => {
    persist(row, {});
  };

  const priceState = (row, input) => inquiryPriceAdjustment(
    input.value,
    row.dataset.catalogPrice,
    { allowBlank: row.dataset.priceTouched !== "1" && !input.value.trim() },
  );

  const setPriceError = (input, validation, { reveal = true } = {}) => {
    const row = input.closest("[data-inquiry-result-row]");
    const error = row?.querySelector("[data-inquiry-price-error]");
    const message = validation.valid ? "" : validation.error;
    input.setCustomValidity(message);
    input.setAttribute("aria-invalid", String(!validation.valid));
    if (error instanceof HTMLElement) {
      error.textContent = reveal ? message : "";
      error.hidden = !reveal || !message;
    }
  };

  const bldState = (row, input) => row.dataset.cleared === "1" && !input.value.trim()
    ? { valid: true, error: "" }
    : inquiryBldSelectionState(
      input.value,
      row.dataset.currentBld,
      { confirmed: row.dataset.bldConfirmed === "1" },
    );

  const setBldError = (input, validation, { reveal = true } = {}) => {
    const row = input.closest("[data-inquiry-result-row]");
    const error = row?.querySelector("[data-inquiry-bld-error]");
    const message = validation.valid ? "" : validation.error;
    input.setCustomValidity(message);
    input.setAttribute("aria-invalid", String(!validation.valid));
    if (error instanceof HTMLElement) {
      error.textContent = reveal ? message : "";
      error.hidden = !reveal || !message;
    }
  };

  const setRowState = (row) => {
    const adjustment = adjustments.get(row.dataset.adjustmentKey) || {};
    const priceInput = row.querySelector("[data-inquiry-tax-price]");
    const bldInput = row.querySelector("[data-inquiry-bld-input]");
    const priceReset = row.querySelector("[data-reset-inquiry-price]");
    const productReset = row.querySelector("[data-reset-inquiry-product]");
    const currentPriceState = priceInput instanceof HTMLInputElement ? priceState(row, priceInput) : null;
    const currentBldState = bldInput instanceof HTMLInputElement ? bldState(row, bldInput) : null;
    if (priceReset instanceof HTMLButtonElement) {
      priceReset.hidden = adjustment.tax_price === undefined && !(currentPriceState && !currentPriceState.valid);
    }
    const cleared = Boolean(adjustment.clear_match);
    const clearLabel = row.querySelector("[data-clear-label]");
    if (clearLabel.hidden === cleared) {
      row.dispatchEvent(new CustomEvent("inquiry-counts-changed", { bubbles: true }));
    }
    if (productReset) productReset.hidden = !(adjustment.target_bld_no || cleared);
    const clearButton = row.querySelector("[data-clear-match]");
    if (clearButton) clearButton.hidden = cleared;
    row.querySelector("[data-match-reason]").hidden = cleared;
    clearLabel.hidden = !cleared;
    const score = row.querySelector('[data-col="score"]');
    score.dataset.original ??= score.textContent;
    score.textContent = cleared ? "" : score.dataset.original;
    const updateButton = row.querySelector("[data-set-catalog-price]");
    if (updateButton) updateButton.hidden = adjustment.tax_price === undefined || row.dataset.bldConfirmed !== "1";
    const saved = row.querySelector("[data-price-saved]");
    if (saved && saved.dataset.model !== row.dataset.currentBld) saved.textContent = "";
    row.classList.toggle(
      "inquiry-row-adjusted",
      adjustments.has(row.dataset.adjustmentKey),
    );
    row.classList.toggle(
      "inquiry-row-invalid",
      Boolean((currentPriceState && !currentPriceState.valid) || (currentBldState && !currentBldState.valid)),
    );
    sync();
  };

  const updatePrice = (row, { revealError = true } = {}) => {
    const input = row.querySelector("[data-inquiry-tax-price]");
    if (!(input instanceof HTMLInputElement) || input.disabled) return true;
    const validation = priceState(row, input);
    const adjustment = current(row);
    if (validation.valid) {
      if (validation.override === null) delete adjustment.tax_price;
      else adjustment.tax_price = validation.override;
    } else {
      delete adjustment.tax_price;
    }
    persist(row, adjustment);
    setPriceError(input, validation, { reveal: revealError });
    setRowState(row);
    return validation.valid;
  };

  const rows = () => root.querySelectorAll("[data-inquiry-result-row][data-adjustment-key]");
  const bind = (row) => {
    const priceInput = row.querySelector("[data-inquiry-tax-price]");
    const bldInput = row.querySelector("[data-inquiry-bld-input]");
    if (row.dataset.corrected) persist(row, {});
    row.dataset.catalogPrice = row.dataset.defaultPrice || "";
    row.dataset.currentBld = row.dataset.conflictCandidates ? "" : row.dataset.defaultBld || "";
    row.dataset.bldConfirmed = "1";
    row.dataset.priceTouched = "0";
    if (bldInput instanceof HTMLInputElement) {
      setBldError(bldInput, bldState(row, bldInput), { reveal: false });
    }
    if (priceInput instanceof HTMLInputElement) {
      priceInput.addEventListener("input", () => {
        const saved = row.querySelector("[data-price-saved]");
        if (saved) saved.textContent = "";
        row.dataset.priceTouched = "1";
        updatePrice(row);
      });
      priceInput.addEventListener("change", () => {
        const validation = validateInquiryPrice(priceInput.value, {
          allowBlank: row.dataset.priceTouched !== "1" && !priceInput.value.trim(),
        });
        if (validation.valid && validation.normalized) priceInput.value = validation.normalized;
        updatePrice(row);
      });
    }
    row.querySelector("[data-reset-inquiry-price]")?.addEventListener("click", () => {
      if (!(priceInput instanceof HTMLInputElement)) return;
      const adjustment = current(row);
      delete adjustment.tax_price;
      persist(row, adjustment);
      const catalogPrice = String(row.dataset.catalogPrice || "").trim();
      priceInput.value = catalogPrice ? formatCatalogPrice(catalogPrice) : "";
      row.dataset.priceTouched = "0";
      setPriceError(priceInput, validateInquiryPrice(priceInput.value, { allowBlank: true }), { reveal: false });
      setRowState(row);
      priceInput.focus();
    });
    setRowState(row);
  };
  rows().forEach(bind);

  const validateAll = ({ beforeFocusInvalid } = {}) => {
    let firstInvalid = null;
    rows().forEach((row) => {
      if (!(row instanceof HTMLTableRowElement)) return;
      const bldInput = row.querySelector("[data-inquiry-bld-input]");
      if (bldInput instanceof HTMLInputElement) {
        const validation = bldState(row, bldInput);
        setBldError(bldInput, validation, { reveal: !validation.valid });
        if (!validation.valid && firstInvalid === null) firstInvalid = bldInput;
      }
      if (!updatePrice(row) && firstInvalid === null) {
        firstInvalid = row.querySelector("[data-inquiry-tax-price]");
      }
      setRowState(row);
    });
    if (!(firstInvalid instanceof HTMLInputElement)) return true;
    if (typeof beforeFocusInvalid === "function") beforeFocusInvalid();
    firstInvalid.focus();
    firstInvalid.scrollIntoView({ block: "center", inline: "nearest" });
    firstInvalid.reportValidity();
    return false;
  };

  // Carry the currently displayed catalog price through manual rematches and paired price updates.
  root.querySelectorAll("[data-inquiry-download-form], [data-inquiry-drawings]").forEach((form) => {
    form.addEventListener("formdata", ({ formData }) => {
      const expected = JSON.parse(formData.get("preview_rows") || "{}");
      rows().forEach(({ dataset }) => {
        const entry = expected[dataset.adjustmentKey];
        if (!entry || dataset.adjustmentKey !== dataset.sourceKey) return;
        entry[0] = dataset.defaultBld || "";
        entry[1] = dataset.catalogPrice === "" ? null : Number(dataset.catalogPrice);
      });
      formData.set("preview_rows", JSON.stringify(expected));
    });
  });

  root.querySelectorAll("[data-inquiry-drawings]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!validateAll()) event.preventDefault();
    });
    form.addEventListener("formdata", (event) => {
      event.formData.set("inquiry_adjustments", JSON.stringify(Object.fromEntries(adjustments)));
    });
  });

  return {
    bind,
    updatePrice,
    bldState,
    current,
    persist,
    remove,
    setBldError,
    setPriceError,
    setRowState,
    validateAll,
  };
};
