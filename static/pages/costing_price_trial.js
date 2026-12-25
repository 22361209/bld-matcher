import { moveActiveIndex } from "../components/combobox.js";
import { isImeCompositionEvent } from "../components/data_grid_controls.js?v=20261105-1";
import { costAmountLabel, costQuantityLabel } from "./costing_numbers.js";

const names = Object.freeze({before: "先扣后算", after: "先算后扣"});
const validFormula = value => Object.hasOwn(names, value);


const dialog = document.querySelector("[data-cost-price-trial]");
const trigger = document.querySelector("[data-cost-price-trial-open]");
if (dialog && trigger) setupPriceTrial(dialog, trigger);

function setupPriceTrial(dialog, trigger) {
  const find = key => dialog.querySelector(`[data-price-trial-${key}]`);
  const options = find("options");
  const radios = [...options.querySelectorAll('input[type="radio"]')];
  const status = find("status");
  const result = find("result");
  const rows = find("rows");
  const pagination = find("pagination");
  const prev = find("prev"), next = find("next"), retry = find("retry");
  const save = find("save"), close = find("close");
  let reading, saving = false, loaded = false, selected = "before", preferred = "before";
  let page = 1, pages = 1, requested = {page: 1, recordId: ""};
  let displayedRecord = "", listPage = 1, searching, searchTimer, activeMatch = -1;
  let matches = [];
  const query = find("query"), candidates = find("candidates");
  const searchStatus = find("search-status"), back = find("back");
  const single = Boolean(dialog.dataset.recordId);

  function select(formula) {
    selected = formula;
    dialog.dataset.formula = formula;
    radios.forEach(radio => { radio.checked = radio.value === formula; });
  }
  function controls() {
    options.disabled = !loaded || saving;
    save.disabled = !loaded || Boolean(reading) || saving || selected === preferred;
    close.disabled = saving;
    prev.disabled = Boolean(reading) || saving || page <= 1;
    next.disabled = Boolean(reading) || saving || page >= pages;
    find("default").textContent = loaded ? `我的默认：${names[preferred]}` : "";
    if (query) {
      query.disabled = saving;
      back.disabled = saving;
    }
    dialog.setAttribute("aria-busy", String(Boolean(reading) || saving));
  }
  function render(payload, recordId) {
    const fragment = document.createDocumentFragment();
    for (const record of payload.rows) {
      const row = document.createElement("tr");
      ["code", "subtotal", "scrap_credit", "before", "after"].forEach(key => {
        const cell = document.createElement(key === "code" ? "th" : "td");
        if (key === "code") cell.scope = "row";
        const value = record[key];
        if (validFormula(key)) {
          cell.textContent = costQuantityLabel(value);
          cell.dataset.priceTrialColumn = key;
        } else {
          cell.textContent = key === "code" ? value : costAmountLabel(value);
        }
        if (value != null) cell.title = String(value);
        row.append(cell);
      });
      fragment.append(row);
    }
    rows.replaceChildren(fragment);
    result.hidden = !payload.rows.length;
    page = payload.page;
    pages = payload.pages;
    displayedRecord = recordId;
    if (!recordId) listPage = page;
    pagination.hidden = Boolean(recordId) || pages <= 1;
    if (back) back.hidden = !recordId;
    find("page").textContent = `第 ${page} / ${pages} 页 · 共 ${payload.total} 个型号`;
    status.textContent = payload.rows.length
      ? (recordId ? "已读取已保存成本。" : `第 ${page} 页已载入，共 ${payload.total} 个型号。`)
      : "没有可试算的成本单。";
  }
  async function json(url, options) {
    const response = await fetch(url, options);
    if (!response.headers.get("content-type")?.includes("application/json")) {
      throw new Error("无法读取试算服务，请重新登录或刷新页面。");
    }
    const payload = await response.json();
    if (!response.ok || !payload.ok) {
      throw new Error(typeof payload.error === "string" ? payload.error : "操作未完成，请重试。");
    }
    return payload;
  }
  async function load(targetPage, initial = false, targetRecord = displayedRecord) {
    if (saving) return;
    reading?.abort();
    const request = new AbortController();
    reading = request;
    const recordId = single ? dialog.dataset.recordId : targetRecord;
    requested = {page: targetPage, recordId};
    const timeout = window.setTimeout(() => request.abort(), 15000);
    const url = new URL(dialog.dataset.previewUrl, location.href);
    url.searchParams.set(recordId ? "record_id" : "page", recordId || String(targetPage));
    status.textContent = "正在读取已保存的成本…";
    retry.hidden = true;
    controls();
    try {
      const payload = await json(url, {headers: {Accept: "application/json"}, signal: request.signal, cache: "no-store"});
      if (reading !== request || !dialog.open) return;
      if (!Array.isArray(payload.rows) || !Number.isInteger(payload.page) || !Number.isInteger(payload.pages)
          || !Number.isInteger(payload.total) || !validFormula(payload.default_formula)) {
        throw new Error("试算结果格式不正确，请刷新页面后重试。");
      }
      preferred = payload.default_formula;
      if (initial) select(preferred);
      loaded = true;
      render(payload, recordId);
    } catch (error) {
      if (reading === request && dialog.open) {
        status.textContent = request.signal.aborted ? "读取超时，请重试。" : error.message;
        retry.hidden = false;
      }
    } finally {
      window.clearTimeout(timeout);
      if (reading === request) {
        reading = undefined;
        controls();
      }
    }
  }

  trigger.addEventListener("click", () => {
    if (dialog.open) return;
    loaded = false;
    preferred = "before";
    page = pages = listPage = 1;
    displayedRecord = "";
    if (query) {
      query.value = "";
      clearSearch();
      back.hidden = true;
    }
    result.hidden = pagination.hidden = retry.hidden = true;
    rows.replaceChildren();
    select("before");
    controls();
    dialog.showModal();
    close.focus();
    load(1, true, "");
  });
  close.addEventListener("click", () => { if (!saving) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    reading?.abort();
    reading = undefined;
    clearSearch();
    trigger.focus();
  });
  radios.forEach(radio => radio.addEventListener("change", () => {
    if (!radio.checked) return;
    select(radio.value);
    controls();
  }));
  retry.addEventListener("click", () => {
    close.focus();
    load(requested.page, !loaded, requested.recordId);
  });
  prev.addEventListener("click", () => {
    if (prev.disabled) return;
    close.focus();
    load(page - 1, false, "");
  });
  next.addEventListener("click", () => {
    if (next.disabled) return;
    close.focus();
    load(page + 1, false, "");
  });

  function clearSearch() {
    window.clearTimeout(searchTimer);
    searchTimer = undefined;
    searching?.abort();
    searching = undefined;
    if (!query) return;
    matches = [];
    activeMatch = -1;
    candidates.hidden = true;
    candidates.replaceChildren();
    query.setAttribute("aria-expanded", "false");
    query.removeAttribute("aria-activedescendant");
    searchStatus.textContent = "";
  }
  function highlightMatch(index) {
    candidates.children[activeMatch]?.setAttribute("aria-selected", "false");
    activeMatch = index;
    const option = candidates.children[index];
    if (!option) return;
    option.setAttribute("aria-selected", "true");
    query.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({block: "nearest"});
  }
  function chooseMatch(index) {
    const match = matches[index];
    if (!match || saving) return;
    clearSearch();
    query.value = match.code;
    result.hidden = pagination.hidden = true;
    back.hidden = false;
    load(1, !loaded, String(match.id));
  }
  async function searchModels(term) {
    const request = new AbortController();
    searching = request;
    const timeout = window.setTimeout(() => request.abort(), 15000);
    const url = new URL(dialog.dataset.modelsUrl, location.href);
    url.searchParams.set("q", term);
    searchStatus.textContent = "正在查找型号…";
    try {
      const payload = await json(url, {headers: {Accept: "application/json"}, signal: request.signal, cache: "no-store"});
      if (searching !== request || !dialog.open || document.activeElement !== query) return;
      if (!Array.isArray(payload.models)) throw new Error("无法读取型号，请重试。");
      matches = payload.models;
      if (!matches.length) {
        searchStatus.textContent = "未找到匹配型号。";
        return;
      }
      candidates.replaceChildren(...matches.map((match, index) => {
        const option = document.createElement("div");
        option.id = candidates.id + "-" + index;
        option.className = "combobox-option";
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        option.textContent = match.code;
        option.addEventListener("click", () => chooseMatch(index));
        return option;
      }));
      candidates.hidden = false;
      query.setAttribute("aria-expanded", "true");
      const exact = matches.findIndex(match => match.code.toLowerCase() === term.toLowerCase());
      if (matches.length === 1 || exact >= 0) highlightMatch(matches.length === 1 ? 0 : exact);
      searchStatus.textContent = payload.more
        ? "只显示前 20 个型号，可继续输入。"
        : `找到 ${matches.length} 个型号。用方向键选择，按 Enter 或 Tab 确认。`;
    } catch (error) {
      if (searching === request && dialog.open) {
        searchStatus.textContent = request.signal.aborted ? "搜索超时，请重试。" : error.message;
      }
    } finally {
      window.clearTimeout(timeout);
      if (searching === request) searching = undefined;
    }
  }
  function scheduleSearch() {
    clearSearch();
    const term = query.value.trim();
    if (!term || saving) return;
    searchTimer = window.setTimeout(() => {
      searchTimer = undefined;
      if (document.activeElement === query && dialog.open) searchModels(term);
    }, 200);
  }
  if (query) {
    query.addEventListener("input", event => {
      if (isImeCompositionEvent(event)) clearSearch();
      else scheduleSearch();
    });
    query.addEventListener("compositionstart", clearSearch);
    query.addEventListener("compositionend", scheduleSearch);
    query.addEventListener("blur", clearSearch);
    query.addEventListener("click", () => {
      if (candidates.hidden && !searching && searchTimer === undefined) scheduleSearch();
    });
    candidates.addEventListener("mousedown", event => event.preventDefault());
    query.addEventListener("keydown", event => {
      if (isImeCompositionEvent(event) || event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "Escape" && (!candidates.hidden || searching || searchTimer !== undefined)) {
        event.preventDefault();
        clearSearch();
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        if (candidates.hidden && !query.value.trim()) return;
        event.preventDefault();
        if (!candidates.hidden) {
          highlightMatch(moveActiveIndex(activeMatch, event.key === "ArrowDown" ? 1 : -1, matches.length));
        } else if (!searching && searchTimer === undefined) {
          scheduleSearch();
        }
      } else if (event.key === "Enter" || (event.key === "Tab" && !event.shiftKey)) {
        if (event.key === "Enter") event.preventDefault();
        if (!candidates.hidden && activeMatch >= 0) chooseMatch(activeMatch);
      }
    });
    back.addEventListener("click", () => {
      if (saving) return;
      clearSearch();
      query.value = "";
      query.focus();
      load(listPage, !loaded, "");
    });
  }
  save.addEventListener("click", async () => {
    if (save.disabled) return;
    const formula = selected;
    const request = new AbortController();
    const timeout = window.setTimeout(() => request.abort(), 15000);
    status.textContent = "正在保存我的试算默认…";
    saving = true;
    controls();
    try {
      const payload = await json(dialog.dataset.defaultUrl, {
        method: "POST", signal: request.signal,
        headers: {Accept: "application/json", "Content-Type": "application/json",
          "X-CSRF-Token": dialog.querySelector('[name="csrf_token"]').value},
        body: JSON.stringify({formula}),
      });
      if (payload.default_formula !== formula) throw new Error("没有收到正确的保存结果，请重新打开试算核对。");
      preferred = formula;
      status.textContent = `已将「${names[formula]}」设为我的试算默认。`;
    } catch (error) {
      status.textContent = request.signal.aborted ? "保存超时。请重新打开试算，核对默认值后再试。" : error.message;
    } finally {
      window.clearTimeout(timeout);
      saving = false;
      controls();
      if (dialog.open) (save.disabled ? close : save).focus();
    }
  });
}
