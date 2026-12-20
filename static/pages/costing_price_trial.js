const names = Object.freeze({before: "先扣后算", after: "先算后扣"});
const validFormula = value => Object.hasOwn(names, value);
const priceText = amount => amount.replace(/^(-?\d+)(?:\.(\d{1,2}))?$/, (_text, integer, fraction = "") =>
  `${integer}.${fraction.padEnd(2, "0")}`);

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
  let page = 1, pages = 1, requested = 1;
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
    dialog.setAttribute("aria-busy", String(Boolean(reading) || saving));
  }
  function render(payload) {
    const fragment = document.createDocumentFragment();
    for (const record of payload.rows) {
      const row = document.createElement("tr");
      ["code", "subtotal", "scrap_credit", "before", "after"].forEach(key => {
        const cell = document.createElement(key === "code" ? "th" : "td");
        if (key === "code") cell.scope = "row";
        // Keep the exact server-rendered decimal. Do not coerce it to a JS number.
        const value = record[key];
        const isPrice = validFormula(key);
        cell.textContent = typeof value === "string" && value !== "" ? (isPrice ? priceText(value) : value) : "—";
        if (isPrice) cell.dataset.priceTrialColumn = key;
        row.append(cell);
      });
      fragment.append(row);
    }
    rows.replaceChildren(fragment);
    result.hidden = !payload.rows.length;
    page = payload.page;
    pages = payload.pages;
    pagination.hidden = single || pages <= 1;
    find("page").textContent = `第 ${page} / ${pages} 页 · 共 ${payload.total} 个型号`;
    status.textContent = payload.rows.length
      ? (single ? "已读取已保存成本。" : `第 ${page} 页已载入，共 ${payload.total} 个型号。`)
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
  async function load(targetPage, initial = false) {
    if (saving) return;
    reading?.abort();
    const request = new AbortController();
    reading = request;
    requested = targetPage;
    const timeout = window.setTimeout(() => request.abort(), 15000);
    const url = new URL(dialog.dataset.previewUrl, location.href);
    url.searchParams.set(single ? "record_id" : "page", single ? dialog.dataset.recordId : String(targetPage));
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
      render(payload);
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
    page = pages = 1;
    result.hidden = pagination.hidden = retry.hidden = true;
    rows.replaceChildren();
    select("before");
    controls();
    dialog.showModal();
    close.focus();
    load(1, true);
  });
  close.addEventListener("click", () => { if (!saving) dialog.close(); });
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    reading?.abort();
    reading = undefined;
    trigger.focus();
  });
  radios.forEach(radio => radio.addEventListener("change", () => {
    if (!radio.checked) return;
    select(radio.value);
    controls();
  }));
  retry.addEventListener("click", () => {
    close.focus();
    load(requested, !loaded);
  });
  prev.addEventListener("click", () => {
    if (prev.disabled) return;
    close.focus();
    load(page - 1);
  });
  next.addEventListener("click", () => {
    if (next.disabled) return;
    close.focus();
    load(page + 1);
  });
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
