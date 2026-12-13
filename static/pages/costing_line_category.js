// Keep the same order of precedence as the server. Pricing groups are always assigned on the server.
const normalize = value => (value ?? "").normalize("NFKC").replace(/\s+/gu, "");
const componentKinds = new Map([["bushing", "衬套组件"], ["ball", "球头组件"]]);
const componentGroups = new Set(componentKinds.values());

function bushingConversion(references, items, target, itemGroup, editing) {
  const ids = new Set(references.bushing_convert_ids || []);
  // Capture the original rows by identity, including a row temporarily removed before undo.
  const candidates = items.filter(item => item.id && ids.has(item.id));
  const excluded = (references.bushing_excluded_terms || []).map(normalize);
  const previous = new WeakMap();
  const manual = new WeakSet();
  const keep = item => {
    const name = normalize(item.name);
    return manual.has(item) || editing.has(item) ||
      ["内包装", "外包装", "包装公共工费", "成品运费"].includes(itemGroup(item)) ||
      ["package", "freight", "adjustment"].includes(item.mode) ||
      ["inner", "outer", "packing_shared", "packing_mixed", "freight"].includes(item.quote_role) ||
      excluded.some(word => name.includes(word));
  };
  let converted = false;
  const change = (original, kind) => {
    const changed = new Set();
    const converting = kind === "bushing";
    if (!original.id || original.kind === "bushing" || !target || converting === converted) return changed;
    converted = converting;
    for (const item of candidates) {
      if (converting) {
        if (keep(item)) continue;
        previous.set(item, {category: item.category, quote_role: item.quote_role});
        item.category = target;
        delete item.quote_role;
      } else {
        const before = previous.get(item);
        previous.delete(item);
        if (!before || item.category !== target || item.quote_role) continue;
        item.category = before.category;
        if (before.quote_role !== undefined) item.quote_role = before.quote_role;
      }
      changed.add(item);
    }
    return changed;
  };
  const edited = item => {
    previous.delete(item);
    manual.add(item);
  };
  return {change, edited, manual};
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
  const contextual = new Set((references.category_context_terms || []).map(normalize));
  const saved = new WeakMap(items.filter(item => item.id).map(item => [item, item.category ?? ""]));
  const savedRoles = new WeakSet(items.filter(item => item.id && item.quote_role));
  const editableRoles = new Set(references.editable_role_ids || []);
  const contexts = new Map(Object.entries(references.category_context_by_id || {}));
  const replaced = new WeakSet();
  const editing = new WeakMap();
  const group = name => groups.get(name);
  const defaultName = key => {
    const name = defaults.get(key);
    return active.has(name) ? name : "";
  };
  const original = item => saved.has(item) && item.category === saved.get(item) && !conversion.manual.has(item);
  const inherited = item => {
    if (original(item)) {
      // A synced category may share its name with an unrelated local category.
      if (contexts.has(item.id)) return contexts.get(item.id);
      if (item.category_id && keys.get(item.category) !== item.category_id) return defaultName(item.category_group);
    }
    return active.has(item?.category) ? item.category : "";
  };
  const itemGroup = item => group(inherited(item));
  const canEditRole = item => editableRoles.has(item.id) && item.category === saved.get(item) && !replaced.has(item);
  const conversion = bushingConversion(references, items, defaultName("衬套组件"), itemGroup, editing);
  const replace = item => {
    replaced.add(item);
    conversion.edited(item);
    editing.delete(item);
    delete item.quote_role;
  };
  const next = previous => {
    const name = inherited(previous);
    const own = componentKinds.get(getKind());
    return !own || group(name) === own ? name : defaultName(own);
  };
  const component = name => componentGroups.has(group(name)) ? name : "";
  const context = item => {
    const current = editing.get(item) ?? inherited(item);
    const previous = items[items.indexOf(item) - 1];
    return component(current) || component(inherited(previous)) || defaultName(componentKinds.get(getKind()));
  };
  const match = (value, item) => {
    const term = normalize(value);
    if (!term || disabled.has(term)) return "";
    const exact = entries.find(entry => entry.key === term);
    if (exact) return exact.name;
    if (shortcuts.has(term) || standardNames.has(term)) return defaultName(shortcuts.get(term) || term);
    if (item && contextual.has(term)) {
      const name = context(item);
      if (name) return name;
    }
    let matches = entries.filter(entry => entry.words.includes(term));
    if (!matches.length) matches = entries.filter(entry => entry.key.includes(term) || entry.words.some(word => word.includes(term)));
    return matches.length === 1 ? matches[0].name : "";
  };
  const resolve = (item, value) => !replaced.has(item) && saved.has(item) && saved.get(item) === value
    ? value : match(value, item) || null;
  const input = (item, value) => {
    // Intermediate IME text must not erase an inherited or just-confirmed component.
    if (!editing.has(item)) editing.set(item, inherited(item));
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
    if (category !== saved.get(item)) delete item.quote_role;
    return true;
  };
  const writeSelection = (item, row) => {
    // Omit untouched labels. The saved row ID identifies the original category even if
    // an administrator subsequently renames it and reuses its name for another group.
    // Missing quote_role means "keep the original" to legacy clients. A deliberate clear must travel explicitly.
    if (savedRoles.has(item) && !item.quote_role) row.quote_role = "";
    if (original(item)) {
      delete row.category;
    } else if (keys.has(item.category)) {
      row.category_key = keys.get(item.category);
      row.category_version = versions.get(row.category_key);
    }
  };
  return {group, itemGroup, canEditRole, replace, match, inherited, next, resolve, input, commit, writeSelection,
    changeKind: conversion.change};
}
