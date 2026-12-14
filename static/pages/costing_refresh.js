const dialog = document.querySelector("dialog.cost-refresh");
const form = document.querySelector("[data-costing-form]");
const money = value => value == null || value === "" ? "未核定" : value;
const rate = {part: "零件", component: "制造成本", tube: "管件", stamping: "材料"};
const clean = () => !form || form.dispatchEvent(new Event("costing:before-refresh", {cancelable: true}));

function append(parent, tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  parent.append(node);
  return node;
}

function results(parent, data) {
  for (const entry of data.blocked) append(parent, "p", `整单保留原价 · ${entry.codes}　${entry.reason}`).className = "review";
  if (data.reviews.length) {
    const group = append(parent, "details", "");
    append(group, "summary", `以下 ${data.reviews.length} 行未取价，保留原金额`);
    for (const row of data.reviews) append(group, "p", `${row.code} 第 ${row.position} 行 · ${row.reason}`);
  }
  for (const row of data.details) {
    const group = append(parent, "details", "");
    group.open = data.details.length <= 3;
    append(group, "summary", `${row.code}　成本 ${money(row.old_cost)} → ${money(row.new_cost)} 元/件`);
    append(group, "p", `明细汇总 ${money(row.old_total)} → ${money(row.new_total)}　制造成本 ${money(row.old_manufacturing)} → ${money(row.new_manufacturing)}`);
    append(group, "p", `建议含税单价 ${money(row.old_sale)} → ${money(row.new_sale)}` +
      (row.manual_cost ? "　保留核定成本" : "") + (row.manual_sale ? "　保留手动报价" : ""));
    for (const line of row.rows) {
      const attribute = line.attribute ? `　${line.old_attribute || "未标明"} → ${line.attribute}` : "";
      append(group, "p", `第 ${line.position} 行　${line.name} · ${rate[line.kind]} ${line.source}　${money(line.old)} → ${line.price}${attribute}`);
    }
  }
}

async function request(action, body) {
  const response = await fetch(dialog.dataset[action], {method: "POST",
    headers: {"Content-Type": "application/json", Accept: "application/json",
      "X-CSRF-Token": dialog.querySelector('[name="csrf_token"]').value}, body: JSON.stringify(body)});
  const result = await response.json();
  if (!response.ok || !result.ok) throw new Error(result.error || "更新失败，请重新核对。");
  return result;
}

if (dialog) {
  const status = dialog.querySelector("[role=status]");
  const content = dialog.querySelector(".cost-refresh-results");
  const close = dialog.querySelector("[data-refresh-close]");
  const apply = dialog.querySelector("[data-refresh-apply]");
  let busy = false;
  let pending;
  let saved = false;
  function loading(value) {
    busy = close.disabled = apply.disabled = value;
  }
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  dialog.addEventListener("close", () => { if (saved) location.reload(); });
  close.addEventListener("click", () => dialog.close());
  document.addEventListener("click", async event => {
    const trigger = event.target.closest("[data-cost-refresh]");
    if (!trigger || busy || !clean()) return;
    const scope = trigger.dataset.costRefresh;
    const body = {scope};
    if (scope === "sheet") {
      const {id, version} = JSON.parse(form.dataset.record);
      Object.assign(body, {id, version});
    }
    apply.hidden = true;
    dialog.querySelector("h2").textContent = scope === "all" ? "更新全部成本单（含筛选外的型号）" : "更新本单成本";
    content.replaceChildren();
    status.textContent = "正在核对价格来源和引用关系…";
    dialog.showModal();
    loading(true);
    try {
      const data = await request("preview", body);
      status.textContent = `共 ${data.total} 单，将更新 ${data.updated_models} 单、${data.updated_rows} 行。保留 ${data.estimates} 行暂估。` +
        (scope === "sheet" ? "子组件按最新资料试算，不改写其他子单。" : "");
      results(content, data);
      pending = {...body, token: data.token};
      apply.hidden = !data.updated_rows;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      loading(false);
    }
  });
  apply.addEventListener("click", async () => {
    if (busy || !pending || !clean()) return;
    loading(true);
    status.textContent = "正在更新成本…";
    try {
      const data = await request("confirm", pending);
      saved = true;
      status.textContent = `已更新 ${data.updated_models} 单、${data.updated_rows} 行。关闭后刷新页面。`;
    } catch (error) {
      status.textContent = error.message + " 请关闭后重新核对。";
    } finally {
      pending = null;
      apply.hidden = true;
      loading(false);
    }
  });
}
