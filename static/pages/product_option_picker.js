import { moveActiveIndex } from "../components/combobox.js?v=20260728-1";

const PICKER_PAGE_IDS = new Set(["products.list", "products.edit"]);
const OPTIONS_ENDPOINT = "/products/options?bilingual=1";
export function parsePickerMultiValue(text) {
  const values = [];
  const seen = new Set();
  String(text || "")
    .replace(/\r\n/g, "\n")
    .replace(/\r/g, "\n")
    .split("\n")
    .forEach((line) => {
      const value = line.trim();
      if (!value) return;
      const key = value.toLowerCase();
      if (seen.has(key)) return;
      seen.add(key);
      values.push(value);
    });
  return values;
}

export function serializePickerMultiValue(values) {
  return values.join("\n");
}

export function filterPickerOptions(options, query) {
  const normalized = String(query || "").trim().toLowerCase();
  if (!normalized) return [...options];
  return options.filter((option) => option.toLowerCase().includes(normalized));
}

export function pickerNewValue(query, options) {
  const value = String(query || "").trim();
  if (!value) return null;
  const key = value.toLowerCase();
  return options.some((option) => option.toLowerCase() === key) ? null : value;
}

export function createOptionPickerState(mode, raw = "") {
  const state = {
    mode: mode === "multi" ? "multi" : "single",
    values: [],
    add(value) {
      const text = String(value || "").trim();
      if (!text) return false;
      if (state.mode === "single") {
        state.values = [text];
        return true;
      }
      const key = text.toLowerCase();
      if (state.values.some((item) => item.toLowerCase() === key)) return false;
      state.values.push(text);
      return true;
    },
    remove(value) {
      const key = String(value || "").toLowerCase();
      const next = state.values.filter((item) => item.toLowerCase() !== key);
      if (next.length === state.values.length) return false;
      state.values = next;
      return true;
    },
    set(raw) {
      if (state.mode === "single") {
        const text = String(raw ?? "");
        state.values = text ? [text] : [];
        return;
      }
      state.values = parsePickerMultiValue(raw);
    },
    serialized() {
      return state.mode === "single" ? state.values[0] || "" : serializePickerMultiValue(state.values);
    },
  };
  state.set(raw);
  return state;
}

export function optionKey(kind, raw) {
  const value = String(raw || "").trim().replace(/\s+/g, " ");
  if (kind === "product_status") {
    return value.replace(/\s/g, "").replace(/(\d+)个?(衬套|球头|橡胶垫)/g, (_, count, term) =>
      count.replace(/^0+(?=\d)/, "") + term);
  }
  return kind === "brand" ? value.toUpperCase() : value;
}

export function findOption(rows, kind, raw) {
  const key = optionKey(kind, raw);
  const original = rows.find((row) => row.kind === kind && row.value === key);
  if (!original?.merged_into) return original;
  return rows.find((row) => row.kind === kind && row.id === original.merged_into);
}

export function bilingualChoices(rows, kind, selected, query) {
  const picked = new Set(selected.map((key) => findOption(rows, kind, key)?.id));
  const term = (text) => optionKey(kind, text).toLowerCase();
  const search = term(query);
  return rows.filter((row) => row.kind === kind && row.active && !row.merged_into && !picked.has(row.id)
    && (!search || [row.en, row.zh].some((text) => term(text).includes(search))));
}

export function exactLabel(row, query) {
  const key = optionKey(row.kind, query).toLowerCase();
  return Boolean(key) && [row.en, row.zh].some((text) => optionKey(row.kind, text).toLowerCase() === key);
}

const labels = { brand: "品牌", item: "产品名称", product_status: "产品状态" };

export function optionText(row, priorValue, priorZh) {
  // A copy or unchanged product keeps its own translation until the conflict is settled.
  const preserve = row.kind === "item" && !row.confirmed && row.value === optionKey("item", priorValue);
  const zh = preserve ? priorZh : row.zh;
  return (row.en || "英文待补") + " / " + (zh || "中文待补") + (row.active ? "" : "（已停用）");
}

// A form keeps one snapshot from opening through submit. Only a successful
// quick-create may advance the revision, after the server has checked it.
const editors = new WeakMap();

function setupEditor(form) {
  const revision = form.elements.namedItem("option_revision");
  const dialog = document.querySelector("[data-picker-dialog]");
  const editor = { rows: [], dialog, pickers: [] };
  const feedback = document.createElement("p");
  feedback.className = "message error full";
  feedback.setAttribute("role", "alert");
  feedback.hidden = true;
  form.prepend(feedback);
  const apply = (snapshot) => {
    if (!snapshot?.revision || !Array.isArray(snapshot.rows)) throw new Error("Invalid product options");
    revision.value = snapshot.revision;
    editor.rows = snapshot.rows;
    for (const picker of editor.pickers) picker.refresh();
    feedback.hidden = true;
  };
  const loadError = () => {
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "linear-button subtle";
    retry.textContent = "重试";
    retry.addEventListener("click", editor.load);
    feedback.replaceChildren("未能载入双语选项，请重新加载。", retry);
    feedback.hidden = false;
  };
  let request;
  editor.load = async () => {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    revision.value = "";
    feedback.hidden = true;
    for (const picker of editor.pickers) picker.pending();
    try {
      const response = await fetch(OPTIONS_ENDPOINT, {
        cache: "no-store", mode: "same-origin", headers: { Accept: "application/json" }, signal: controller.signal,
      });
      if (!response.ok) throw new Error("Options unavailable");
      const result = await response.json();
      if (!controller.signal.aborted) apply(result.option_data);
    } catch {
      if (!controller.signal.aborted) loadError();
    }
  };
  form.addEventListener("reset", () => {
    request?.abort();
    editor.rows = [];
    for (const picker of editor.pickers) picker.reset();
  });
  form.addEventListener("submit", (event) => {
    if (revision.value || event.submitter?.hasAttribute("formaction")) return;
    event.preventDefault();
    loadError();
    feedback.scrollIntoView({ block: "nearest" });
  }, true);
  if (dialog) {
    const quick = dialog.querySelector("form");
    const error = quick.querySelector("[role=alert]");
    let commit;
    let saving = false;
    editor.add = (kind, value, select) => {
      commit = select;
      editor.kind = kind;
      quick.reset();
      error.hidden = true;
      dialog.querySelector("[data-quick-title]").textContent = "新增" + labels[kind];
      for (const field of ["en", "zh"]) {
        const input = quick.elements.namedItem(field);
        input.required = field === (kind === "product_status" ? "zh" : "en");
        input.placeholder = input.required ? "必填" : "可稍后补充";
      }
      quick.elements.namedItem(/[\u3400-\u9fff]/.test(value) ? "zh" : "en").value = value;
      dialog.showModal();
      (quick.querySelector("input:required:placeholder-shown") || quick.querySelector("[name=en]")).focus();
    };
    dialog.addEventListener("cancel", (event) => { if (saving) event.preventDefault(); });
    dialog.querySelectorAll("[data-quick-close]").forEach((button) => {
      button.addEventListener("click", () => { if (!saving) dialog.close(); });
    });
    quick.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (saving) return;
      const payload = new FormData(quick);
      payload.set("kind", editor.kind);
      payload.set("revision", revision.value);
      error.hidden = true;
      saving = true;
      quick.inert = true;
      try {
        const response = await fetch(quick.action, {
          method: "POST", mode: "same-origin", body: payload, headers: { Accept: "application/json" },
        });
        const result = await response.json();
        if (!response.ok || !result.ok) {
          error.textContent = result.error || "新增失败，请核对后重试。";
          error.hidden = false;
          return;
        }
        apply(result.option_data);
        const created = editor.rows.find((row) => row.id === result.created_id);
        dialog.close();
        commit(created.value);
      } catch {
        error.textContent = "无法确认新增结果。请在基础信息中核对，避免重复新增。";
        error.hidden = false;
      } finally {
        quick.inert = false;
        saving = false;
      }
    });
  }
  editor.pickers = Array.from(form.querySelectorAll("[data-option-picker]"), (host) => setupPicker(host, editor));
  editors.set(form, editor);
}

function setupPicker(host, editor) {
  const field = host.dataset.pickerField;
  const multi = host.dataset.pickerMode === "multi";
  const input = host.querySelector("[data-picker-input]");
  const value = host.querySelector("[data-picker-value]");
  const dropdown = host.querySelector("[data-picker-dropdown]");
  const chips = host.querySelector("[data-picker-chips]");
  const state = createOptionPickerState(host.dataset.pickerMode, value.value);
  const original = value.value;
  let priorValue = original;
  let priorZh = host.dataset.priorZh;
  const locate = (raw) => findOption(editor.rows, field, raw);
  const hint = input.placeholder;
  let cursor = -1;
  let typing = false;
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  dropdown.id = "product-options-" + field;
  dropdown.setAttribute("role", "listbox");
  input.setAttribute("aria-controls", dropdown.id);
  const close = () => {
    dropdown.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    cursor = -1;
  };
  const display = (raw) => {
    const row = locate(raw);
    if (!row) return raw ? raw + "（待核对）" : "";
    return optionText(row, priorValue, priorZh);
  };
  const render = () => {
    value.value = state.serialized();
    typing = false;
    input.setCustomValidity("");
    input.value = multi ? "" : display(value.value);
    input.title = input.value;
    if (!chips) return;
    chips.replaceChildren();
    chips.hidden = state.values.length === 0;
    const shown = new Set();
    for (const raw of state.values) {
      const key = locate(raw)?.value ?? raw;
      if (shown.has(key)) continue;
      shown.add(key);
      const chip = document.createElement("span");
      chip.className = "product-option-picker-chip";
      const remove = document.createElement("button");
      remove.type = "button";
      remove.setAttribute("aria-label", "移除 " + display(raw));
      remove.textContent = "×";
      remove.addEventListener("click", () => {
        state.values = state.values.filter((item) => (locate(item)?.value ?? item) !== key);
        render();
        input.focus();
        open();
      });
      chip.append(display(raw), remove);
      chips.append(chip);
    }
  };
  const choose = (raw) => {
    if (multi) state.add(raw);
    else state.set(raw);
    render();
    if (multi) open();
    else close();
  };
  const open = () => {
    if (input.readOnly) return;
    const query = typing ? input.value.trim() : "";
    const rows = bilingualChoices(editor.rows, field, multi ? state.values : [], query);
    dropdown.replaceChildren();
    cursor = -1;
    input.removeAttribute("aria-activedescendant");
    const button = () => {
      const b = document.createElement("button");
      b.type = "button";
      b.tabIndex = -1;
      b.setAttribute("role", "option");
      b.id = dropdown.id + "-" + dropdown.children.length;
      b.className = "product-option-picker-option";
      dropdown.append(b);
      return b;
    };
    for (const row of rows) {
      const b = button();
      for (const text of [row.en || "英文待补", row.zh || "中文待补"]) {
        const span = document.createElement("span");
        span.textContent = text;
        b.append(span);
      }
      b.addEventListener("click", () => choose(row.value));
    }
    if (editor.dialog && !editor.rows.some((row) => row.kind === field && exactLabel(row, query))) {
      const b = button();
      b.classList.add("product-option-picker-add");
      b.textContent = "＋ 新增" + labels[field] + (query ? "「" + query + "」" : "");
      b.addEventListener("click", () => {
        close();
        editor.add(field, query, choose);
      });
    }
    if (!dropdown.children.length) {
      const empty = document.createElement("p");
      empty.className = "product-option-picker-empty";
      empty.textContent = "没有可选项，请联系基础信息管理员。";
      dropdown.append(empty);
    }
    dropdown.hidden = false;
    input.setAttribute("aria-expanded", "true");
  };
  input.addEventListener("focus", () => {
    if (!multi && !typing) input.select();
    open();
  });
  input.addEventListener("click", () => { if (dropdown.hidden) open(); });
  input.addEventListener("input", () => {
    typing = Boolean(input.value);
    if (!typing && !multi) state.set("");
    value.value = state.serialized();
    input.setCustomValidity(typing ? "请从下拉列表中选择，或清空输入。" : "");
    open();
  });
  const selectExact = () => {
    if (!typing) return false;
    const exact = bilingualChoices(editor.rows, field, multi ? state.values : [], input.value)
      .filter((row) => exactLabel(row, input.value));
    if (exact.length !== 1) return false;
    choose(exact[0].value);
    return true;
  };
  input.addEventListener("blur", () => {
    selectExact();
    close();
  });
  dropdown.addEventListener("mousedown", (event) => event.preventDefault());
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape" && (typing || !dropdown.hidden)) {
      event.preventDefault();
      event.stopPropagation();
      render();
      close();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (dropdown.hidden) open();
      const options = dropdown.querySelectorAll("button");
      cursor = moveActiveIndex(cursor, event.key === "ArrowDown" ? 1 : -1, options.length);
      options.forEach((entry, i) => {
        entry.classList.toggle("active", i === cursor);
        if (i === cursor) {
          input.setAttribute("aria-activedescendant", entry.id);
          entry.scrollIntoView({ block: "nearest" });
        }
      });
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (dropdown.hidden) open();
      else if (cursor >= 0) dropdown.querySelectorAll("button")[cursor]?.click();
      else if (typing && !selectExact()) {
        const candidates = dropdown.querySelectorAll("button:not(.product-option-picker-add)");
        if (candidates.length === 1) candidates[0].click();
      }
    }
  });
  const controller = {
    setValue(raw, sourceZh) {
      priorValue = raw;
      priorZh = sourceZh;
      state.set(raw || "");
      render();
    },
    reset() {
      priorValue = original;
      priorZh = host.dataset.priorZh;
      state.set(original);
      close();
      render();
    },
    pending() {
      input.readOnly = true;
      input.placeholder = "正在读取基础信息…";
      close();
    },
    refresh() {
      input.readOnly = false;
      input.placeholder = hint;
      if (!typing) render();
    },
  };
  host._optionPicker = controller;
  return controller;
}

export function setProductOptionPickerValue(scope, field, value, sourceZh) {
  const controller = scope?.querySelector('[data-picker-field="' + field + '"]')?._optionPicker;
  if (!controller) return false;
  controller.setValue(value, sourceZh);
  return true;
}

export function loadProductOptions(form) {
  return editors.get(form)?.load();
}

if (typeof document !== "undefined" && PICKER_PAGE_IDS.has(document.body?.dataset.page || "")) {
  const form = document.querySelector("[data-option-picker]")?.closest("form");
  if (form) {
    setupEditor(form);
    if (document.body.dataset.page === "products.edit") loadProductOptions(form);
  }
}
