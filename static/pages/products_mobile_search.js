const formatFilterValues = (values) => {
  const normalized = values.map((value) => (value === "" ? "空值" : value));
  if (normalized.length <= 2) return normalized.join("、");
  return `${normalized.slice(0, 2).join("、")} 等${normalized.length}项`;
};

export const summarizeProductCatalogFilters = (state) => {
  const items = [];
  const bld = String(state?.bld || "").trim();
  const oe = String(state?.oe || "").trim();
  const language = state?.language || "en";
  const status = state?.status || "active";
  const filters = state?.filters || {};

  if (bld) items.push({ key: "bld", label: "关键词", value: bld });
  if (oe) items.push({ key: "oe", label: "OE", value: oe });
  if (language !== "en") {
    items.push({ key: "lang", label: "语言", value: language === "zh" ? "中文" : language });
  }
  if (status !== "active") {
    const statusLabel = status === "all" ? "全部" : status === "inactive" ? "停用" : status;
    items.push({ key: "status", label: "状态", value: statusLabel });
  }
  if (Array.isArray(filters.brand) && filters.brand.length) {
    items.push({ key: "brand", label: "品牌", value: formatFilterValues(filters.brand) });
  }
  if (Array.isArray(filters.item) && filters.item.length) {
    items.push({ key: "item", label: "品名", value: formatFilterValues(filters.item) });
  }
  if (Array.isArray(filters.product_status) && filters.product_status.length) {
    items.push({
      key: "product_status",
      label: "产品状态",
      value: formatFilterValues(filters.product_status),
    });
  }

  return {
    active: items.length > 0,
    count: items.length,
    items,
    summaryText: items.map((item) => `${item.label}: ${item.value}`).join(" · "),
  };
};

export const clearProductCatalogUrl = (currentHref) => {
  const url = new URL(currentHref);
  url.search = "";
  url.hash = "products-results";
  return url.toString();
};

const syncSearchClearButtons = (searchForm) => {
  if (!searchForm?.querySelectorAll) return;
  searchForm.querySelectorAll(".search-input-wrap").forEach((wrap) => {
    const input = wrap.querySelector("input");
    const clearButton = wrap.querySelector(".search-clear");
    if (input && clearButton) clearButton.hidden = !input.value;
  });
};

export const setupMobileProductSearch = ({
  modal,
  panel,
  searchForm,
  fab,
  badge,
  filterBar,
  filterSummary,
  filterOpenTrigger,
  filterResetButton,
  closeTriggers = [],
  clearButton = null,
  onClear = () => {},
  onCancel = () => {},
  documentRef = typeof document !== "undefined" ? document : null,
  windowRef = typeof window !== "undefined" ? window : null,
} = {}) => {
  let open = false;

  const focusPreferredInput = () => {
    const bld = searchForm?.querySelector?.("#bld-search");
    const oe = searchForm?.querySelector?.("#oe-search");
    const target = !bld?.value && oe?.value ? oe : bld || oe;
    target?.focus?.({ preventScroll: true });
  };

  const openModal = () => {
    if (!modal || !panel || open) return;
    open = true;
    modal.classList.add("is-open");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    fab?.setAttribute("aria-expanded", "true");
    documentRef?.body?.classList?.add("modal-open");
    syncSearchClearButtons(searchForm);
    focusPreferredInput();
  };

  const closeModal = ({ restoreFocus = true, cancelled = false } = {}) => {
    if (!modal || !panel || !open) return;
    open = false;
    modal.classList.remove("is-open");
    panel.removeAttribute("role");
    panel.removeAttribute("aria-modal");
    fab?.setAttribute("aria-expanded", "false");
    documentRef?.body?.classList?.remove("modal-open");
    if (cancelled) onCancel();
    if (restoreFocus) fab?.focus?.({ preventScroll: true });
  };

  const triggerClear = () => {
    if (open) closeModal({ restoreFocus: true, cancelled: false });
    onClear();
  };

  const syncFilterState = (state) => {
    const summary = summarizeProductCatalogFilters(state);
    if (fab) {
      fab.classList?.toggle("is-filtered", summary.active);
      fab.setAttribute(
        "aria-label",
        summary.active ? `搜索与筛选（已启用 ${summary.count} 项）` : "搜索与筛选",
      );
    }
    if (badge) {
      badge.hidden = !summary.active;
      badge.textContent = summary.active ? String(summary.count) : "";
    }
    if (filterBar) filterBar.hidden = !summary.active;
    if (filterSummary) filterSummary.textContent = summary.summaryText;
    syncSearchClearButtons(searchForm);
    return summary;
  };

  fab?.addEventListener("click", openModal);
  filterOpenTrigger?.addEventListener("click", openModal);
  filterResetButton?.addEventListener("click", triggerClear);
  clearButton?.addEventListener("click", triggerClear);
  closeTriggers.forEach((trigger) => {
    trigger?.addEventListener("click", () => {
      closeModal({ restoreFocus: true, cancelled: true });
    });
  });

  // Inside the mobile modal, inline input clear buttons clear the field without closing the modal.
  searchForm?.addEventListener?.(
    "click",
    (event) => {
      if (!open) return;
      const inlineClear = event.target?.closest?.(".search-clear");
      if (!inlineClear) return;
      const input = inlineClear.closest?.(".search-input-wrap")?.querySelector?.("input");
      if (!input) return;
      event.preventDefault();
      event.stopPropagation();
      input.value = "";
      inlineClear.hidden = true;
      input.focus?.({ preventScroll: true });
    },
    true,
  );

  const mediaQuery = windowRef?.matchMedia?.("(max-width: 760px)");
  mediaQuery?.addEventListener?.("change", (event) => {
    if (!event.matches && open) closeModal({ restoreFocus: false, cancelled: true });
  });

  return {
    isOpen: () => open,
    openModal,
    closeModal,
    clearFilters: triggerClear,
    syncFilterState,
  };
};
