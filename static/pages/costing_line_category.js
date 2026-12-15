// Keep the same order of precedence as the server. Pricing groups are always assigned on the server.
const normalize = value => (value ?? "").normalize("NFKC").replace(/\s+/gu, "");
const componentKinds = new Map([["bushing", "衬套组件"], ["ball", "球头组件"]]);
const componentGroups = new Set(componentKinds.values());

function bushingConversion(references, items, target, itemGroup, editing) {
  const ids = new Set(references.bushing_convert_ids || []);
  // Capture the original rows by identity, including a row temporarily removed before undo.
  const candidates = items.filter(item => item.id && ids.has(item.id));
  const previous = new WeakMap();
  const manual = new WeakSet();
  const keep = item => manual.has(item) || editing.has(item) ||
    ["内包装", "外包装", "包装公共工费", "成品运费"].includes(itemGroup(item)) ||
    ["package", "freight", "adjustment"].includes(item.mode);
  let converted = false;
  const change = (original, kind) => {
    const changed = new Set();
    const converting = kind === "bushing";
    if (!original.id || original.kind === "bushing" || !target || converting === converted) return changed;
    converted = converting;
    for (const item of candidates) {
      if (converting) {
        if (keep(item)) continue;
        previous.set(item, item.category);
        item.category = target;
      } else {
        const before = previous.get(item);
        previous.delete(item);
        if (!before || item.category !== target) continue;
        item.category = before;
      }
      changed.add(item);
    }
    return changed;
  };
  const edited = item => {
    previous.delete(item);
    manual.add(item);
  };
  return {change, edited, manual, hasPrevious: item => previous.has(item)};
}

export function createLineCategories(references, items, getKind = () => "arm") {
  const entries = Object.entries(references.category_aliases || {}).map(([name, words]) => ({
    name, key: normalize(name), words: words.map(normalize),
  }));
  const active = new Set(entries.map(entry => entry.name));
  const keys = new Map(Object.entries(references.category_keys || {}));
  const versions = new Map(Object.entries(references.category_versions || {}));
  const disabled = new Set((references.category_disabled_terms || []).map(normalize));
  const groups = new Map(Object.entries(references.category_groups || {}));
  const defaults = new Map(Object.entries(references.category_defaults || {}));
  const shortcuts = new Map(Object.entries(references.category_shortcuts || {}));
  const standardNames = new Set(shortcuts.values());
  const saved = new WeakMap(items.filter(item => item.id).map(item => [item, item.category ?? ""]));
  // Existing and copied rows have assigned categories. A newly inserted row's
  // previous-line or template default is only a suggestion until edited.
  const confirmed = new WeakSet(items);
  // Selecting a different child replaces its old use. A deliberate category
  // edit *after* selection applies only to that particular child.
  const uses = new WeakMap();
  const populated = new WeakSet(items.filter(item => item.id || item.cost_source || item.name || item.product_code));
  const savedGroups = new Map(Object.entries(references.saved_category_groups || {}));
  const replaced = new WeakSet();
  const editing = new WeakMap();
  const group = name => groups.get(name);
  const defaultName = key => {
    const name = defaults.get(key);
    return active.has(name) ? name : "";
  };
  const original = item => saved.has(item) && item.category === saved.get(item) &&
    (!conversion.manual.has(item) || !keys.has(item.category));
  const inherited = item => {
    if (original(item)) {
      // A synced category may share its name with an unrelated local category.
      if (item.category_id && keys.get(item.category) !== item.category_id) return defaultName(item.category_group);
    }
    return active.has(item?.category) ? item.category : "";
  };
  // Saved groups remain valid even if the category has been renamed and disabled.
  // Only a new selection uses the active catalogue.
  const itemGroup = item => original(item) && savedGroups.has(item.id)
    ? savedGroups.get(item.id) : group(inherited(item));
  const conversion = bushingConversion(references, items, defaultName("衬套组件"), itemGroup, editing);
  const replace = item => {
    replaced.add(item);
    conversion.edited(item);
    editing.delete(item);
  };
  const partSelected = (item, rematched, part) => {
    const source = part.cost_source;
    const sourceGroup = source?.kind === "component" && part.category_group;
    const wasPopulated = populated.has(item);
    populated.add(item);
    const sameUse = sourceGroup && item.cost_source?.origin === source.origin &&
      (uses.get(item) === source.origin || item.source_info?.component_use?.origin === source.origin);
    if (!sameUse) uses.delete(item);
    // An accepted replacement cannot inherit the previous part's pre-conversion fee.
    // Untouched, saved component categories still resolve by their original identity.
    if (rematched || conversion.hasPrevious(item)) {
      confirmed.delete(item);
      replace(item);
    }
    const switching = getKind() === "arm" && wasPopulated && !sameUse;
    if (componentGroups.has(sourceGroup) && (!confirmed.has(item) || switching) && itemGroup(item) !== sourceGroup) {
      replace(item);
      item.category = defaultName(sourceGroup);
    }
  };
  const candidates = value => {
    const term = normalize(value);
    if (!term || disabled.has(term)) return [];
    const exact = entries.find(entry => entry.key === term);
    if (exact) return [exact.name];
    if (shortcuts.has(term) || standardNames.has(term)) {
      return [defaultName(shortcuts.get(term) || term)].filter(Boolean);
    }
    let matches = entries.filter(entry => entry.words.includes(term));
    if (!matches.length) matches = entries.filter(entry => entry.key.includes(term) || entry.words.some(word => word.includes(term)));
    return matches.map(entry => entry.name);
  };
  const match = value => {
    const matches = candidates(value);
    return matches.length === 1 ? matches[0] : "";
  };
  const resolve = (item, value) => !replaced.has(item) && saved.has(item) && saved.get(item) === value
    ? value : match(value) || null;
  const input = (item, value) => {
    // Intermediate IME text must not erase an inherited or just-confirmed component.
    if (!editing.has(item)) editing.set(item, inherited(item));
    confirmed.add(item);
    if (item.cost_source?.kind === "component") uses.set(item, item.cost_source.origin);
    conversion.edited(item);
    item.category = value;
  };
  const commit = field => {
    const item = items[Number(field.dataset.itemIndex)];
    const category = resolve(item, field.value);
    if (category === null) {
      field.setAttribute("aria-invalid", "true");
      return false;
    }
    editing.delete(item);
    field.removeAttribute("aria-invalid");
    field.value = item.category = category;
    return true;
  };
  const writeSelection = (item, row) => {
    // Omit untouched labels. The saved row ID identifies the original category even if
    // an administrator subsequently renames it and reuses its name for another group.
    if (original(item)) {
      delete row.category;
    } else if (keys.has(item.category)) {
      row.category_key = keys.get(item.category);
      row.category_version = versions.get(row.category_key);
      if (getKind() === "arm" && item.cost_source?.kind === "component" && uses.get(item) === item.cost_source.origin) {
        row.confirm_component_use = true;
      }
    }
  };
  return {group, itemGroup, defaultName, replace, partSelected, candidates, match, inherited, resolve, input, commit, writeSelection,
    changeKind: conversion.change};
}
