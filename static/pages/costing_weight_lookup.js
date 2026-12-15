import {costAmountLabel, costQuantityLabel} from "./costing_numbers.js";

const codeOf = (item) => String(item.product_code || "").trim();
const codeKey = value => String(value || "").trim().toLowerCase();
const stampingGroups = new Set(["焊接组件", "衬套组件", "球头组件", "成品总装"]);
const confirmedStamp = item => item.scrap_expected || item.weight_source?.kind === "stamping" ||
  item.grade_source?.kind === "stamping";

function clearAutomaticPrice(item) {
  if (item.grade_source || item.grade_choice) item.grade_choice = null;
  delete item.grade_source;
  if (!item.auto_grade_price) return false;
  delete item.grade_price_action;
  delete item.auto_grade_price;
  item.unit_price = "";
  return true;
}

// A hand-edited weight detaches scrap, but the user still chose this material's rate.
function retainGrade(item) {
  const source = item.weight_source;
  if (source?.kind !== "stamping") return;
  const {kind, source_id, product_code} = source;
  item.grade_source = {kind, source_id, product_code};
  if (item.weight_choice) item.grade_choice = item.weight_choice;
}

// Key requests by row object, since inserting/deleting another row changes its table index.
export function createWeightLookup({items, lookup, notify, categoryGroup = item => item.category_group || item.category,
  available = true}) {
  // An unresolved category cannot trigger a lookup or clear existing scrap evidence.
  const isStampGroup = item => !item.cost_source && stampingGroups.has(categoryGroup(item));
  const isCharge = item => {
    const group = categoryGroup(item);
    return Boolean(item.cost_source) || Boolean(group) && !stampingGroups.has(group);
  };
  const states = new WeakMap();
  const state = (item) => states.get(item);
  const canLookup = item => available && item.mode === "weight" && isStampGroup(item);
  // The code cell fires once per character. Keep the last confirmed material
  // independently of the current formula and any intermediate text in the cell.
  const stamps = new WeakMap();
  const remember = item => {
    const source = item.weight_source || item.grade_source || item.estimate_weight;
    const code = codeKey(item.product_code);
    const review = Boolean(item.scrap_expected || item.estimate_scrap_expected || item.weight_source || item.estimate_weight);
    // A template can flag an unverified stamping before any material is chosen.
    if (!source && review && !stamps.get(item)?.source) stamps.set(item, {code, review});
    if (source?.kind !== "stamping" || !source.source_id || !source.product_code) return;
    const {kind, source_id, product_code} = source;
    stamps.set(item, {source: {kind, source_id, product_code}, code, review,
      action: item.grade_price_action, token: item.grade_choice || item.weight_choice,
      price: item.auto_grade_price ? item.unit_price : null});
  };
  items.forEach(remember);
  const sameStamp = item => {
    const saved = stamps.get(item);
    if (!saved || !isStampGroup(item)) return;
    const code = codeKey(item.product_code);
    if (code ? code === codeKey(saved.source?.product_code ?? saved.code) : !saved.code) return saved;
  };
  const restoreStamp = (item, saved) => {
    if (!saved || item.weight_source) return;
    // Returning to the same material retains its review obligation, never the
    // detached weight or scrap quantity. Only a new lookup can verify those.
    if (saved.review) {
      if (item.mode === "weight") item.scrap_expected = true;
      if (item.mode === "estimate" && item.estimate_mode === "weight") item.estimate_scrap_expected = true;
    }
    if (!saved.source || item.grade_source) return;
    item.grade_source = saved.source;
    if (saved.token) item.grade_choice = saved.token;
    else delete item.grade_choice;
    if (saved.price != null && !String(item.unit_price ?? "").trim()) {
      item.unit_price = saved.price;
      item.grade_price_action = saved.action;
      item.auto_grade_price = true;
      return true;
    }
  };
  const reclassify = item => {
    if (!isCharge(item)) {
      // A new row can have its code and formula before it receives a category.
      if (item.mode === "weight" || item.mode === "estimate" && item.estimate_mode === "weight") {
        notify(item, restoreStamp(item, sameStamp(item)) ? "priceReset" : undefined);
      }
      return;
    }
    remember(item);
    if (item.mode === "estimate") {
      delete stamps.get(item)?.parked;
      clearAutomaticPrice(item);
      if (item.estimate_mode === "weight") {
        item.estimate_weight = null;
        item.estimate_scrap_expected = false;
      }
    }
    if (item.mode !== "weight") return;
    if (!confirmedStamp(item) && !item.auto_grade_price && !state(item)) return notify(item);
    states.delete(item);
    delete item.weight_source;
    item.weight_choice = null;
    item.scrap_expected = false;
    notify(item, clearAutomaticPrice(item) ? "priceReset" : "manual");
  };
  const cancelCharge = item => {
    if (!state(item)) return;
    states.delete(item);
    if (!item.weight_source && isCharge(item)) item.scrap_expected = false;
    notify(item, "manual");
  };
  // Typing in the code cell detaches the old source before a candidate is confirmed.
  const checkpoint = (item) => {
    const prior = state(item);
    const stamp = stamps.has(item) ? {...stamps.get(item)} : null;
    const keys = ["weight", "weight_source", "weight_choice", "scrap_expected", "unit_price", "auto_grade_price",
      "grade_source", "grade_choice", "estimate_weight", "estimate_scrap_expected", "grade_price_action"];
    const saved = Object.fromEntries(keys.filter(key => key in item).map(key => [key, item[key]]));
    return () => {
      if (stamp) stamps.set(item, stamp);
      else stamps.delete(item);
      for (const key of keys) delete item[key];
      Object.assign(item, saved);
      if (!prior) states.delete(item);
      else if (prior.phase === "loading") {
        states.set(item, {phase: "edited"});
        resolve(item);
      } else states.set(item, prior);
    };
  };
  const changed = (item, codeEdited = true) => {
    const saved = sameStamp(item);
    if (codeEdited && saved && (item.weight_source || item.grade_source || item.estimate_weight)
        && saved.code === codeKey(item.product_code) && state(item)?.phase !== "loading") return false;
    const reset = !saved && (codeEdited || isCharge(item)) && clearAutomaticPrice(item);
    if (saved && !codeOf(item)) retainGrade(item);
    const restored = restoreStamp(item, saved);
    if (item.mode === "estimate" && item.estimate_mode === "weight" && codeEdited) {
      // A partial keystroke is not a new weight selection. Only put back the
      // exact snapshot detached by typing, never one detached by manual input.
      const prior = stamps.get(item);
      if (!saved) {
        if (prior?.source && item.estimate_weight?.source_id === prior.source.source_id) prior.parked = item.estimate_weight;
        item.estimate_weight = null;
      } else if (saved.parked && codeKey(item.product_code) === codeKey(saved.parked.product_code)
          && String(item.weight).trim() === String(saved.parked.gross_weight).trim()) {
        item.estimate_weight = saved.parked;
        delete saved.parked;
      }
    }
    if (item.mode !== "weight") return;
    if (!codeEdited && !codeOf(item)) return;
    if (!isStampGroup(item) || !confirmedStamp(item)) {
      states.delete(item);
      notify(item, reset || restored ? "priceReset" : undefined);
      return false;
    }
    if (item.weight_source?.kind === "stamping") item.scrap_expected = true;
    delete item.weight_source;
    item.weight_choice = null;
    if (!available) {
      states.delete(item);
      notify(item, reset || restored ? "priceReset" : "manual");
      return false;
    }
    states.set(item, {phase: "edited"});
    notify(item, reset || restored ? "priceReset" : undefined);
  };
  const manual = (item) => {
    // Even between codes, entering a weight revokes the parked weight.
    // Keep the material identity available for its price only.
    delete stamps.get(item)?.parked;
    if (isCharge(item)) item.scrap_expected = false;
    else {
      retainGrade(item);
      if (item.weight_source?.kind === "stamping") item.scrap_expected = true;
    }
    delete item.weight_source;
    item.weight_choice = null;
    remember(item);
    states.set(item, {phase: "manual"});
    notify(item, "manual");
  };
  const choose = (item, candidate) => {
    if (!available || item.mode !== "weight" || !items.includes(item)) return;
    if (!isStampGroup(item)) return cancelCharge(item);
    if (candidate.kind !== "stamping") return;
    const previousGrade = item.weight_source || item.grade_source || sameStamp(item)?.source;
    if (previousGrade && previousGrade.source_id !== candidate.source_id) clearAutomaticPrice(item);
    delete item.grade_source;
    delete item.grade_choice;
    item.weight_choice = candidate.token;
    item.weight_source = candidate;
    item.weight = candidate.gross_weight;
    item.scrap_expected = true;
    if (!String(item.unit_price ?? "").trim() && String(candidate.unit_price ?? "").trim()) {
      item.unit_price = candidate.unit_price;
      item.grade_price_action = "selected";
      item.auto_grade_price = true;
    }
    remember(item);
    states.delete(item);
    notify(item, candidate.kind);
  };
  const clearMode = (item) => {
    states.delete(item);
    if (!stamps.get(item)?.source) remember(item);
    if (item.mode === "estimate") retainGrade(item);
    else {
      delete item.grade_price_action;
      delete item.auto_grade_price;
      delete item.grade_source;
      delete item.grade_choice;
    }
    if (item.weight_source || item.weight_choice) {
      delete item.weight_source;
      item.weight_choice = null;
    }
    item.scrap_expected = false;
  };
  const resolve = (item, force = false) => {
    if (!available || item.mode !== "weight") return;
    if (!isStampGroup(item)) return cancelCharge(item);
    const prior = state(item);
    if (prior?.phase === "loading") return prior.task;
    if (!force && prior?.phase !== "edited") return;
    const code = codeOf(item);
    if (!code) {
      if (item.weight) {
        states.set(item, {phase: "missing", message: "编码为空，请核对手填重量。"});
        notify(item);
      } else manual(item);
      return;
    }
    const request = {phase: "loading"};
    states.set(item, request);
    notify(item);
    const current = () => state(item) === request && item.mode === "weight" && codeOf(item) === code && items.includes(item);
    request.task = (async () => {
      try {
        const result = await lookup(code, "stamping");
        if (!current()) return;
        if (!isStampGroup(item)) return cancelCharge(item);
        if (result.ok === false && result.error) {
          states.set(item, {phase: "error", message: result.error});
          notify(item);
          return;
        }
        const candidates = result.candidates.filter(candidate => candidate.kind === "stamping");
        // Refreshing a saved choice can reuse its exact catalog identity, even when the code has several specifications.
        const previousSource = item.weight_source || item.grade_source || sameStamp(item)?.source;
        const match = previousSource ? candidates.find((option) =>
          option.kind === previousSource.kind && option.source_id === previousSource.source_id)
          : candidates.length === 1 ? candidates[0] : undefined;
        if (match?.gross_weight != null) {
          choose(item, match);
          return;
        }
        if (candidates.length && candidates.some((option) => option.gross_weight != null)) {
          const message = previousSource && !match ? "原材料来源已失效，请重新选择。" : "";
          states.set(item, {phase: "multiple", candidates, message});
        } else {
          const message = !result.available ? "当前无重量资料，请核对手填重量。" : candidates.length ? "来源缺少有效重量。" : "编码未匹配，请核对手填重量。";
          states.set(item, {phase: "missing", message});
        }
      } catch {
        if (!current()) return;
        if (!isStampGroup(item)) return cancelCharge(item);
        states.set(item, {phase: "error", message: "取重失败，可重试或手填。"});
      }
      notify(item);
    })();
    return request.task;
  };
  const unresolved = () => items.find((item) => {
    const phase = state(item)?.phase;
    return canLookup(item) && phase && phase !== "manual";
  });
  const removed = (item) => {
    if (state(item)?.phase === "loading") states.set(item, {phase: "edited"});
  };
  const settle = async () => {
    await Promise.all(items.map((item) => resolve(item)));
    return unresolved();
  };
  const refreshStamps = () => Promise.all(items.map((item) => {
    // Only an explicit category edit may detach a stamping from its source.
    if (canLookup(item) && confirmedStamp(item)) return resolve(item, true);
  }));
  return {state, canLookup, reclassify, checkpoint, changed, manual, choose, clearMode, resolve,
    settle, unresolved, removed, refreshStamps};
}

export function weightLookupControls(item, index, controller, editable) {
  const region = document.createElement("div");
  region.dataset.weightLookup = "";
  region.className = "costing-weight-lookup";
  const action = (label, fn) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "link-button";
    button.textContent = label;
    button.addEventListener("click", fn);
    region.append(button);
  };
  if (!controller.canLookup(item)) return region;
  const entry = controller.state(item);
  const note = (str) => {
    const text = document.createElement("small");
    text.setAttribute("role", "status");
    text.textContent = str;
    region.append(text);
  };
  if (entry?.phase === "multiple") {
    if (entry.message) note(entry.message);
    const select = document.createElement("select");
    select.setAttribute("aria-label", `第 ${index + 1} 项选择重量来源`);
    select.add(new Option("选择重量来源…", ""));
    entry.candidates.forEach((option, n) => {
      const label = ["冲压件", option.name, option.model, option.spec, option.pieces ? `每条出 ${costQuantityLabel(option.pieces)} 件` : "", option.net_weight != null ? `净重 ${costAmountLabel(option.net_weight)} kg` : "", option.gross_weight == null ? "重量待补" : `毛重 ${costAmountLabel(option.gross_weight)} kg`, option.source_id?.slice(-8)].filter(Boolean).join(" · ");
      const choice = new Option(label, String(n));
      choice.disabled = option.gross_weight == null;
      select.add(choice);
    });
    select.addEventListener("change", () => {
      if (controller.state(item) === entry && select.value !== "") controller.choose(item, entry.candidates[Number(select.value)]);
    });
    region.append(select);
  } else if (entry?.message) note(entry.message);
  else if (entry?.phase === "loading") note("正在取重…");
  if (editable && codeOf(item) && !item.weight_source && (!entry || entry.phase === "manual")) {
    action("冲压件取重", () => controller.resolve(item, true));
  }
  if (editable && ["error", "missing", "multiple"].includes(entry?.phase)) {
    if (entry.phase === "error") action("重试", () => controller.resolve(item, true));
    action(item.weight ? "确认手填重量" : "手填重量", () => {
      controller.manual(item);
      if (!item.weight) document.querySelector(`[data-item-index="${index}"][data-item-field="weight"]`)?.focus();
    });
  }
  return region;
}

export function weightSourceDetails(item, controller, editable) {
  const row = document.createElement("div");
  row.className = "costing-weight-source";
  const source = item.weight_source;
  const summary = document.createElement("span");
  if (source?.kind === "stamping") {
    summary.textContent = `冲压件 ${source.product_code} · ${source.name || ""} ${source.spec || ""} · 毛重 ${costAmountLabel(source.gross_weight, "待补")} kg · 净重 ${costAmountLabel(source.net_weight, "待补")} kg · 单片废料 ${costAmountLabel(source.scrap_weight, "待补")} kg`;
  } else summary.textContent = "重量来源：手工录入";
  row.append(summary);
  if (editable && source && codeOf(item) && controller.canLookup(item)) {
    const refresh = document.createElement("button");
    refresh.className = "link-button";
    refresh.type = "button";
    refresh.textContent = "重新取重";
    refresh.addEventListener("click", () => controller.resolve(item, true));
    row.append(refresh);
  }
  return row;
}

export function showWeightOrigin(row, item) {
  const input = row.querySelector('[data-item-field="weight"]');
  const unit = input?.nextElementSibling;
  if (!unit) return;
  const source = item.weight_source;
  unit.textContent = source ? "kg ✓" : "kg";
  input.title = unit.title = source ? `已取冲压件 ${source.product_code} 重量，可展开资料查看。` : "";
}
