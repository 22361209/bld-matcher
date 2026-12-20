const dialog = document.querySelector("[data-cost-plan]");
const open = document.querySelector("[data-cost-plan-open]");
if (dialog && open) setup(dialog, open);

function setup(dialog, open) {
  const el = key => dialog.querySelector(`[data-plan-${key}]`);
  const run = el("run"), editor = el("editor"), select = el("select"), existing = el("existing");
  const query = el("query"), model = el("model"), find = el("find"), calculate = el("calculate");
  const name = el("name"), remove = el("delete"), status = el("status"), editorStatus = el("editor-status");
  const result = el("result"), checks = [...editor.querySelectorAll("input[type=checkbox]")];
  const allowed = new Set(checks.map(box => box.value));
  const key = `bld.cost-plan.v1.${dialog.dataset.owner}`;
  let plans = [];
  let pending;

  function readPlans() {
    const data = JSON.parse(localStorage.getItem(key) || "[]");
    if (!Array.isArray(data)) return [];
    return data.filter(row => row && typeof row.name === "string" && typeof row.id === "string"
      && Array.isArray(row.groups) && row.groups.length && row.groups.every(group => allowed.has(group)));
  }
  function reloadPlans() {
    try {
      plans = readPlans();
      return true;
    } catch {
      plans = [];
      return false;
    }
  }
  function syncControlState() {
    query.disabled = !select.value;
    find.disabled = !select.value || !query.value.trim();
    model.disabled = !select.value || model.options.length < 2;
    calculate.disabled = !select.value || !model.value;
  }
  function clearResult() {
    result.replaceChildren();
    result.hidden = true;
  }
  function cancelRequest() {
    pending?.abort();
    pending = undefined;
  }
  function syncPlanOptions(preferred) {
    select.replaceChildren(new Option(plans.length ? "请选择方案" : "暂无方案，请先新建", ""),
      ...plans.map(plan => new Option(plan.name, plan.id)));
    select.value = plans.some(plan => plan.id === preferred) ? preferred : "";
    syncControlState();
  }
  function resetModels(placeholder = "请先查找型号") {
    model.replaceChildren(new Option(placeholder, ""));
    syncControlState();
  }
  function showRun(preferred) {
    editor.hidden = true;
    run.hidden = false;
    syncPlanOptions(preferred);
    if (!preferred) resetModels();
    el("manage").focus();
  }
  function showEditor(id) {
    existing.replaceChildren(new Option("新建方案", ""), ...plans.map(plan => new Option(plan.name, plan.id)));
    const current = plans.find(plan => plan.id === id);
    existing.value = current?.id || "";
    name.value = current?.name || "";
    checks.forEach(box => { box.checked = current?.groups.includes(box.value) || false; });
    remove.hidden = !current;
    editorStatus.textContent = "";
  }
  function savePlans(next, preferred) {
    try {
      localStorage.setItem(key, JSON.stringify(next));
    } catch {
      editorStatus.textContent = "当前浏览器无法保存方案。已保留本次输入。";
      return;
    }
    plans = next;
    clearResult();
    status.textContent = "";
    showRun(preferred);
  }

  open.addEventListener("click", () => {
    const preferred = select.value;
    const loaded = reloadPlans();
    editor.hidden = true;
    run.hidden = false;
    query.value = "";
    syncPlanOptions(preferred);
    resetModels();
    status.textContent = loaded ? "" : "无法读取浏览器中保存的方案。";
    clearResult();
    dialog.showModal();
    (plans.length ? select : el("manage")).focus();
  });
  el("close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { cancelRequest(); open.focus(); });
  el("manage").addEventListener("click", () => {
    cancelRequest();
    const loaded = reloadPlans();
    run.hidden = true;
    editor.hidden = false;
    showEditor(select.value);
    if (!loaded) editorStatus.textContent = "无法读取浏览器中保存的方案。";
    name.focus();
  });
  el("back").addEventListener("click", () => showRun(select.value));
  existing.addEventListener("change", () => showEditor(existing.value));
  editor.addEventListener("submit", event => {
    event.preventDefault();
    const label = name.value.trim(), groups = checks.filter(box => box.checked).map(box => box.value);
    if (!label || !groups.length) {
      editorStatus.textContent = "请填写方案名称并至少选择一个类别。";
      return;
    }
    let latest;
    try { latest = readPlans(); } catch {
      editorStatus.textContent = "无法读取已有方案，请重试。";
      return;
    }
    if (latest.some(plan => plan.id !== existing.value && plan.name.toLowerCase() === label.toLowerCase())) {
      editorStatus.textContent = "这个方案名称已经存在。";
      return;
    }
    if (!existing.value && latest.length >= 50) {
      editorStatus.textContent = "最多保存 50 个方案，请先删除不用的方案。";
      return;
    }
    if (existing.value && !latest.some(plan => plan.id === existing.value)) {
      editorStatus.textContent = "这个方案已被删除，请返回后重新选择。";
      return;
    }
    const id = existing.value || Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
    const next = [...latest.filter(plan => plan.id !== id), { id, name: label, groups }];
    savePlans(next, id);
  });
  remove.addEventListener("click", () => {
    const current = plans.find(plan => plan.id === existing.value);
    if (!current || !window.confirm(`删除方案「${current.name}」？不会修改成本单。`)) return;
    try {
      savePlans(readPlans().filter(plan => plan.id !== current.id), "");
    } catch {
      editorStatus.textContent = "无法读取已有方案，请重试。";
    }
  });

  async function get(url, params, apply) {
    cancelRequest();
    const task = new AbortController();
    pending = task;
    const target = new URL(url, location.href);
    target.search = params;
    try {
      const response = await fetch(target, { headers: { Accept: "application/json" }, signal: task.signal });
      if (!response.headers.get("content-type")?.includes("application/json")) {
        throw new Error("无法获取数据。请确认仍有成本明细权限，或刷新页面后重试。");
      }
      const payload = await response.json();
      if (!response.ok || !payload.ok) throw new Error(payload.error || "暂时无法完成，请重试。");
      if (pending === task && dialog.open) apply(payload);
    } catch (error) {
      if (pending === task && dialog.open) status.textContent = error.message;
    } finally {
      if (pending === task) pending = undefined;
    }
  }
  select.addEventListener("change", () => {
    cancelRequest();
    status.textContent = "";
    clearResult();
    syncControlState();
  });
  query.addEventListener("input", () => {
    cancelRequest();
    resetModels();
    clearResult();
    status.textContent = "";
  });
  model.addEventListener("change", () => {
    cancelRequest();
    clearResult();
    status.textContent = "";
    syncControlState();
  });
  el("search").addEventListener("submit", event => {
    event.preventDefault();
    if (find.disabled) return;
    resetModels("正在查找…");
    clearResult();
    status.textContent = "正在查找型号…";
    get(dialog.dataset.modelsUrl, new URLSearchParams({ q: query.value.trim() }), payload => {
      resetModels(payload.models.length ? "请选择型号" : "没有匹配的成本单");
      model.append(...payload.models.map(row => new Option(row.code, row.id)));
      if (payload.models.length === 1) model.value = payload.models[0].id;
      status.textContent = payload.more ? "仅显示前 20 条，请输入更完整的型号。" : "";
      syncControlState();
      if (model.value) calculate.focus();
      else if (payload.models.length) model.focus();
    });
  });
  el("compute").addEventListener("submit", event => {
    event.preventDefault();
    const plan = plans.find(row => row.id === select.value);
    if (!plan || calculate.disabled) return;
    clearResult();
    status.textContent = "正在测算…";
    const params = new URLSearchParams({ model: model.value });
    plan.groups.forEach(group => params.append("group", group));
    get(dialog.dataset.calculateUrl, params, payload => {
      status.textContent = "";
      renderResult(result, payload.result);
    });
  });
}

function renderResult(container, data) {
  const node = (tag, text) => Object.assign(document.createElement(tag), { textContent: text });
  const money = value => value == null ? "—" : `${value} 元/件`;
  const total = node("h3", data.net_cost == null ? `${data.code}：无可计算金额` : `${data.code}：${money(data.net_cost)}`);
  const list = document.createElement("dl");
  for (const row of data.groups) {
    const label = row.line_count ? row.group + (row.missing_count ? `（${row.missing_count} 行无金额）` : "")
      : `${row.group}（无明细）`;
    list.append(node("dt", label), node("dd", money(row.amount)));
  }
  list.append(node("dt", "明细合计"), node("dd", money(data.subtotal)),
    node("dt", "废料抵减"), node("dd", money(data.scrap_credit)));
  container.append(total, list);
  if (data.note) container.append(node("p", data.note));
  if (data.unclassified_count) container.append(node("p", `原单有 ${data.unclassified_count} 行未归类，本次未计入。`));
  container.hidden = false;
}
