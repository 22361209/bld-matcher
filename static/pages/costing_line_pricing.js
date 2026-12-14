// A reference identifies a single chosen result. Equal product codes can belong to
// different catalogues or suppliers. Typed codes are never automatic bindings.
const sourceNames = {part: "零件", tube: "管件", component: "自制组件成本单"};
const identity = new WeakMap();
const identityKey = item => JSON.stringify([item.product_code, item.supplier].map(value => String(value ?? "").trim()));

export const sourceName = item => sourceNames[item.cost_source?.kind] ?? "";
export const readOnlyUnitPrice = item => item.mode === "unit" && ["tube", "component"].includes(item.cost_source?.kind);

export function rememberSource(item) {
  if (item.cost_source) identity.set(item, identityKey(item));
  else identity.delete(item);
}

export function sourceProblem(item) {
  if (!item.cost_source || !identity.has(item) || identity.get(item) === identityKey(item)) return "";
  return "修改了已引用的编码或供应商。请重新选择来源，或在「资料」中解除引用后手填。";
}

export function setManualUnitPrice(item, value) {
  item.unit_price = value;
  delete item.auto_grade_price;
  delete item.grade_price_action;
  if (item.cost_source?.kind === "part") item.part_price_mode = "manual";
}

export function releaseSource(item) {
  item.cost_source = null;
  delete item.part_price_mode;
  delete item.picked_price_fraction;
  delete item.copy_price_from;
  delete item.unit_price_display;
  item.unit_price = "";
  identity.delete(item);
}

export function sourceDetails(item, index, editable) {
  const note = document.createElement("div");
  note.className = "costing-source-note";
  const source = item.cost_source;
  const description = source ? `引用${sourceName(item)}「${source.code}」。` : "";
  note.textContent = description + (item.mode === "estimate" ? "暂估金额是整行合计，不乘用量，也不随来源价格更新。"
    : readOnlyUnitPrice(item) ? "单价由来源提供，可调整用量或改用暂估。"
    : "手调单价后仍关联来源，确认更新成本时会采用来源价格。要保留手填价格，可改用暂估或先解除引用。");
  if (source && editable) {
    const release = document.createElement("button");
    release.type = "button";
    release.className = "link-button";
    release.dataset.releaseSource = index;
    release.textContent = "解除引用";
    note.append(release);
  }
  return note;
}

export const MODES = {fixed: "直接金额", estimate: "暂估", unit: "按件计算", weight: "按重量计算",
  package: "包装分摊", freight: "按重量运费", adjustment: "调整 / 返还"};
export const MODE_NUMBERS = {
  fixed: ["amount"], adjustment: ["amount"], unit: ["unit_price", "quantity"],
  weight: ["unit_price", "quantity", "weight", "processing_fee"], freight: ["unit_price", "weight"],
  package: ["unit_price", "units_per_box", "length", "width", "height", "strap_rate"],
};
export const NUMERIC_FIELDS = new Set(Object.values(MODE_NUMBERS).flat());
MODE_NUMBERS.estimate = [...NUMERIC_FIELDS];
