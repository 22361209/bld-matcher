import test from "node:test";
import assert from "node:assert/strict";
import { setupCatalogControlChanges } from "../../static/pages/catalog_controls.js";
import {
  clearProductCatalogUrl,
  setupMobileProductSearch,
  summarizeProductCatalogFilters,
} from "../../static/pages/products_mobile_search.js";
import {
  copyTextToClipboard,
  resolveProductDetailTemplate,
  setupProductDetailModal,
} from "../../static/pages/product_detail_modal.js";

import {
  createProductCatalogRequestGate,
  productCatalogFragmentUrl,
  productCatalogHistoryUrl,
  productCatalogMutationUrl,
  productCatalogRequiresFullNavigation,
  productCatalogState,
} from "../../static/pages/product_catalog_navigation.js";

test("switching languages clears translated item choices before submitting the next search", () => {
  let change;
  let submitted;
  const selected = new Set(["左控制臂", "右控制臂"]);
  const form = {
    querySelectorAll(selector) {
      if (selector === "[data-catalog-language]") {
        return [{ addEventListener(event, run) { assert.equal(event, "change"); change = run; } }];
      }
      assert.equal(selector, "[data-products-filter-param][name='item']");
      return Array.from(selected, (value) => ({ remove: () => selected.delete(value) }));
    },
    requestSubmit() { submitted = [...selected]; },
  };
  setupCatalogControlChanges(form);
  change();
  assert.deepEqual(submitted, []);
});

test("switching languages inside mobile search modal clears item filters without auto-submitting", () => {
  let change;
  let submitted = 0;
  const selected = new Set(["左控制臂"]);
  const form = {
    querySelectorAll(selector) {
      if (selector === "[data-catalog-language]") {
        return [{ addEventListener(event, run) { change = run; } }];
      }
      return Array.from(selected, (value) => ({ remove: () => selected.delete(value) }));
    },
    requestSubmit() { submitted += 1; },
  };
  setupCatalogControlChanges(form, { shouldAutoSubmit: () => false });
  change();
  assert.equal(selected.size, 0);
  assert.equal(submitted, 0);
});

test("fragment requests preserve repeated filters and drop the hash", () => {
  assert.equal(
    productCatalogFragmentUrl(
      "/products/fragment",
      "http://127.0.0.1:5055/products?brand=HONDA&brand=TOYOTA&page=2#products-results"
    ),
    "http://127.0.0.1:5055/products/fragment?brand=HONDA&brand=TOYOTA&page=2"
  );
});

test("fragment requests resolve server-provided relative catalog URLs", () => {
  assert.equal(
    productCatalogFragmentUrl(
      "/products/fragment",
      "/products?bld=K-CODEX-INLINE-ACCEPT#products-results",
      "http://localhost:5071/products?bld=K6001B"
    ),
    "http://localhost:5071/products/fragment?bld=K-CODEX-INLINE-ACCEPT"
  );
});

test("catalog state preserves blank and repeated filters", () => {
  assert.deepEqual(
    productCatalogState(
      "http://127.0.0.1:5055/products?bld=K8&status=all&brand=&brand=HONDA&item=Arm&page=3"
    ),
    {
      bld: "K8",
      oe: "",
      status: "all",
      language: "en",
      visibility: "all",
      page: 3,
      filters: { brand: ["", "HONDA"], item: ["Arm"], product_status: [] },
    }
  );
});

test("history URLs keep query state and normalize the results hash", () => {
  assert.equal(
    productCatalogHistoryUrl("http://127.0.0.1:5055/products?oe=54500#old"),
    "/products?oe=54500#products-results"
  );
});

test("creating a product keeps the chosen catalog language and management scope", () => {
  for (const visibility of ["all", "visible", "neither"]) {
    assert.equal(
      productCatalogMutationUrl(
        "/products?bld=NEW-PRODUCT",
        `http://127.0.0.1:5055/products?lang=zh&visibility=${visibility}&bld=OLD-PRODUCT`
      ),
      "http://127.0.0.1:5055/products?bld=NEW-PRODUCT&lang=zh&visibility=all"
    );
  }
});

test("brand preview state uses full navigation while ordinary catalog state stays inline", () => {
  const ordinary = "http://127.0.0.1:5055/products?brand=HONDA#products-results";
  const preview = "http://127.0.0.1:5055/products?brand=HONDA&brand_preview=1#products-results";
  const nextPage = "http://127.0.0.1:5055/products?brand=HONDA&page=2#products-results";

  assert.equal(productCatalogRequiresFullNavigation(ordinary, nextPage, false, true), false);
  assert.equal(productCatalogRequiresFullNavigation(ordinary, preview, false, true), true);
  assert.equal(productCatalogRequiresFullNavigation(preview, nextPage, false, true), true);
  assert.equal(productCatalogRequiresFullNavigation(nextPage, nextPage, true, true), true);
  assert.equal(productCatalogRequiresFullNavigation(preview, nextPage, false, false), false);
});

test("request generations reject stale responses", () => {
  const gate = createProductCatalogRequestGate();
  const first = gate.begin();
  const second = gate.begin();
  assert.equal(gate.isCurrent(first), false);
  assert.equal(gate.isCurrent(second), true);
});

const createMockElement = () => {
  const classes = new Set();
  const attributes = new Map();
  const listeners = new Map();
  return {
    hidden: false,
    textContent: "",
    value: "",
    focused: false,
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle: (name, force) => {
        const next = force === undefined ? !classes.has(name) : Boolean(force);
        if (next) classes.add(name);
        else classes.delete(name);
        return next;
      },
    },
    setAttribute: (key, value) => attributes.set(key, String(value)),
    getAttribute: (key) => attributes.get(key) ?? null,
    removeAttribute: (key) => attributes.delete(key),
    addEventListener: (type, handler) => {
      const list = listeners.get(type) || [];
      list.push(handler);
      listeners.set(type, list);
    },
    dispatch: (type, event = {}) => {
      (listeners.get(type) || []).forEach((handler) => handler(event));
    },
    focus() {
      this.focused = true;
    },
  };
};

test("summarizeProductCatalogFilters identifies empty and active filter summaries", () => {
  const empty = summarizeProductCatalogFilters(
    productCatalogState("http://127.0.0.1:5055/products")
  );
  assert.equal(empty.active, false);
  assert.equal(empty.count, 0);
  assert.equal(empty.summaryText, "");

  const filtered = summarizeProductCatalogFilters(
    productCatalogState(
      "http://127.0.0.1:5055/products?bld=K6001B&lang=zh&status=all&brand=&brand=HYUNDAI&brand=KIA"
    )
  );
  assert.equal(filtered.active, true);
  assert.equal(filtered.count, 4);
  assert.equal(
    filtered.summaryText,
    "关键词: K6001B · 语言: 中文 · 状态: 全部 · 品牌: 空值、HYUNDAI 等3项"
  );
});

test("clearProductCatalogUrl strips query parameters and keeps the results anchor", () => {
  assert.equal(
    clearProductCatalogUrl("http://127.0.0.1:5055/products?bld=K6001B&lang=zh&page=2#old"),
    "http://127.0.0.1:5055/products#products-results"
  );
});

test("setupMobileProductSearch manages modal open/close, clear, badge sync, and desktop resize", () => {
  const modal = createMockElement();
  const panel = createMockElement();
  const fab = createMockElement();
  const badge = createMockElement();
  const filterBar = createMockElement();
  const filterSummary = createMockElement();
  const filterOpenTrigger = createMockElement();
  const filterResetButton = createMockElement();
  const closeBackdrop = createMockElement();
  const clearButton = createMockElement();
  const bldInput = createMockElement();
  const oeInput = createMockElement();
  const inlineClear = createMockElement();
  const body = createMockElement();

  const searchForm = createMockElement();
  searchForm.querySelector = (selector) => {
    if (selector === "#bld-search") return bldInput;
    if (selector === "#oe-search") return oeInput;
    return null;
  };
  searchForm.querySelectorAll = () => [{
    querySelector: (selector) => (selector === "input" ? bldInput : inlineClear),
  }];

  let mediaChangeHandler = null;
  const windowRef = {
    matchMedia: () => ({
      matches: true,
      addEventListener: (_event, handler) => { mediaChangeHandler = handler; },
    }),
  };

  let cleared = 0;
  let cancelled = 0;
  const controller = setupMobileProductSearch({
    modal,
    panel,
    searchForm,
    fab,
    badge,
    filterBar,
    filterSummary,
    filterOpenTrigger,
    filterResetButton,
    closeTriggers: [closeBackdrop],
    clearButton,
    onClear: () => { cleared += 1; },
    onCancel: () => { cancelled += 1; },
    documentRef: { body },
    windowRef,
  });

  // Initial sync without active filters hides badge and top filter bar.
  controller.syncFilterState(productCatalogState("http://127.0.0.1:5055/products"));
  assert.equal(fab.classList.contains("is-filtered"), false);
  assert.equal(badge.hidden, true);
  assert.equal(filterBar.hidden, true);

  // Opening via FAB sets dialog semantics and focuses BLD input.
  fab.dispatch("click");
  assert.equal(controller.isOpen(), true);
  assert.equal(modal.classList.contains("is-open"), true);
  assert.equal(panel.getAttribute("role"), "dialog");
  assert.equal(panel.getAttribute("aria-modal"), "true");
  assert.equal(fab.getAttribute("aria-expanded"), "true");
  assert.equal(body.classList.contains("modal-open"), true);
  assert.equal(bldInput.focused, true);

  // Clicking inline clear button inside open modal clears input without closing modal.
  bldInput.value = "K6001B";
  let prevented = false;
  let stopped = false;
  searchForm.dispatch("click", {
    target: {
      closest: (selector) => (selector === ".search-clear" ? {
        ...inlineClear,
        closest: () => ({ querySelector: () => bldInput }),
      } : null),
    },
    preventDefault: () => { prevented = true; },
    stopPropagation: () => { stopped = true; },
  });
  assert.equal(bldInput.value, "");
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.equal(controller.isOpen(), true);

  // Closing via backdrop cancels, removes dialog role, and restores focus to FAB.
  closeBackdrop.dispatch("click");
  assert.equal(controller.isOpen(), false);
  assert.equal(modal.classList.contains("is-open"), false);
  assert.equal(panel.getAttribute("role"), null);
  assert.equal(body.classList.contains("modal-open"), false);
  assert.equal(cancelled, 1);
  assert.equal(fab.focused, true);

  // Active filter sync shows FAB badge and top summary bar.
  controller.syncFilterState(productCatalogState("http://127.0.0.1:5055/products?oe=54500&lang=zh"));
  assert.equal(fab.classList.contains("is-filtered"), true);
  assert.equal(badge.hidden, false);
  assert.equal(badge.textContent, "2");
  assert.equal(filterBar.hidden, false);
  assert.equal(filterSummary.textContent, "OE: 54500 · 语言: 中文");

  // Clear button inside modal closes modal and triggers onClear.
  filterOpenTrigger.dispatch("click");
  assert.equal(controller.isOpen(), true);
  clearButton.dispatch("click");
  assert.equal(controller.isOpen(), false);
  assert.equal(cleared, 1);

  // Top bar reset also triggers onClear.
  filterResetButton.dispatch("click");
  assert.equal(cleared, 2);

  // Resizing from mobile to desktop auto-closes open modal cleanly.
  fab.dispatch("click");
  assert.equal(controller.isOpen(), true);
  mediaChangeHandler({ matches: false });
  assert.equal(controller.isOpen(), false);
  assert.equal(cancelled, 2);
});

test("resolveProductDetailTemplate finds both card-local and desktop id-referenced templates", () => {
  const cardTemplate = { dataset: { productId: "42", productBldNo: "K6007RB" } };
  const mobileTrigger = {
    closest: (selector) => (selector === "[data-product-mobile-card]" ? {
      querySelector: (inner) => (inner === "[data-product-detail-template]" ? cardTemplate : null),
    } : null),
  };
  assert.equal(resolveProductDetailTemplate(mobileTrigger, null), cardTemplate);

  const otherTemplate = { dataset: { productId: "99" }, getAttribute: () => "99" };
  const desktopTrigger = {
    dataset: { productDetailId: "42" },
    closest: () => null,
  };
  const root = {
    querySelectorAll: () => [otherTemplate, cardTemplate],
  };
  assert.equal(resolveProductDetailTemplate(desktopTrigger, root), cardTemplate);
});

test("copyTextToClipboard uses navigator.clipboard and falls back to execCommand inside dialog", async () => {
  const written = [];
  const asyncOk = await copyTextToClipboard("13219141", {
    navigatorRef: { clipboard: { writeText: async (text) => { written.push(text); } } },
    documentRef: null,
  });
  assert.equal(asyncOk, true);
  assert.deepEqual(written, ["13219141"]);

  let appended = null;
  let removed = false;
  let execCommandCalled = "";
  const textarea = {
    value: "",
    style: {},
    setAttribute() {},
    focus() {},
    select() {},
    setSelectionRange() {},
    remove() { removed = true; },
  };
  const fallbackOk = await copyTextToClipboard("TC7902", {
    navigatorRef: { clipboard: { writeText: async () => { throw new Error("blocked"); } } },
    documentRef: {
      createElement: (tag) => {
        assert.equal(tag, "textarea");
        return textarea;
      },
      execCommand: (cmd) => {
        execCommandCalled = cmd;
        return true;
      },
    },
    fallbackContainer: {
      appendChild: (node) => { appended = node; },
    },
  });
  assert.equal(fallbackOk, true);
  assert.equal(appended, textarea);
  assert.equal(textarea.value, "TC7902");
  assert.equal(execCommandCalled, "copy");
  assert.equal(removed, true);
});

test("setupProductDetailModal populates BLD header, copies OE chips with toast, toggles mode, and cleans up on close", async () => {
  const dialog = createMockElement();
  dialog.dataset = { detailMode: "view" };
  dialog.open = true;
  let closedCount = 0;
  dialog.close = () => {
    dialog.open = false;
    closedCount += 1;
  };
  const bldHeading = createMockElement();
  const body = { scrollTop: 120 };
  let replacedNodes = [];
  const content = {
    replaceChildren: (...nodes) => { replacedNodes = nodes; },
  };
  const footer = createMockElement();
  footer.hidden = true;
  const toast = createMockElement();
  toast.hidden = true;
  const closeButton = createMockElement();
  const docBody = createMockElement();

  const timers = [];
  const windowRef = {
    setTimeout: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    clearTimeout: () => {},
  };

  const copiedCodes = [];
  const controller = setupProductDetailModal({
    dialog,
    bldHeading,
    body,
    content,
    footer,
    toast,
    closeTriggers: [closeButton],
    copyText: async (code) => {
      copiedCodes.push(code);
      return code !== "FAIL-CODE";
    },
    documentRef: { body: docBody },
    windowRef,
  });

  const clonedFragment = { kind: "cloned-detail" };
  const template = {
    dataset: { productId: "77", productBldNo: "K6007RB" },
    content: { cloneNode: (deep) => { assert.equal(deep, true); return clonedFragment; } },
  };

  assert.equal(controller.populate(template), true);
  assert.equal(bldHeading.textContent, "K6007RB");
  assert.equal(dialog.dataset.productId, "77");
  assert.equal(dialog.dataset.detailMode, "view");
  assert.equal(footer.hidden, true);
  assert.equal(body.scrollTop, 0);
  assert.deepEqual(replacedNodes, [clonedFragment]);
  assert.equal(docBody.classList.contains("modal-open"), true);

  // Clicking an OE chip copies code, marks chip copied, and displays lightweight toast.
  const chip = createMockElement();
  chip.dataset = { copyCode: "13219141" };
  const copied = await controller.handleCopyChip(chip);
  assert.equal(copied, true);
  assert.deepEqual(copiedCodes, ["13219141"]);
  assert.equal(chip.classList.contains("is-copied"), true);
  assert.equal(toast.hidden, false);
  assert.equal(toast.textContent, "已复制 13219141");

  // Running scheduled timers clears copied highlight and hides toast.
  timers.forEach((fn) => fn());
  assert.equal(chip.classList.contains("is-copied"), false);
  assert.equal(toast.hidden, true);

  // Reserved edit mode toggles data-detail-mode and reveals footer slot.
  assert.equal(controller.setMode("edit"), "edit");
  assert.equal(dialog.dataset.detailMode, "edit");
  assert.equal(footer.hidden, false);
  assert.equal(controller.setMode("view"), "view");
  assert.equal(footer.hidden, true);

  // Clicking backdrop closes dialog, and handleClosed resets state.
  dialog.dispatch("click", { target: dialog });
  assert.equal(closedCount, 1);
  controller.handleClosed();
  assert.equal(bldHeading.textContent, "产品详细信息");
  assert.equal(dialog.dataset.productId, "");
  assert.deepEqual(replacedNodes, []);
  assert.equal(docBody.classList.contains("modal-open"), false);
});
