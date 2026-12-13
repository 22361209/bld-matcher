import {setupPartChoice} from "./costing_part_choice.js";

const normalize = value => value.normalize("NFKC").replace(/\s+/g, "").toLowerCase();

// Keep unmatched input separate from an explicit choice of 未分类 (the empty string).
export function matchPartCategories(categories, rules, query) {
  const term = normalize(query);
  const matches = [];
  let value;
  for (const name of [...categories, ""]) {
    if (!name && term && term !== "未分类") continue;
    const label = name || "未分类";
    const key = normalize(label);
    const example = rules.get(name)?.find(word => word.includes(term) || term.endsWith(word));
    if (key.includes(term) || example) {
      matches.push({name, label, detail: key.includes(term) ? "" : example});
      if (key === term) value = name;
    }
  }
  if (!term) value = "";
  else if (matches.length === 1) value = matches[0].name;
  return {matches, value};
}

export function setupPartCategory(input) {
  const ids = new Map(JSON.parse(input.dataset.categories).map(({name, id}) => [name, id]));
  const categories = [...ids.keys()];
  const rules = new Map(Object.entries(JSON.parse(input.dataset.categoryRules)));
  let manual = false;
  const picker = setupPartChoice(input, {
    match: query => matchPartCategories(categories, rules, query),
    registered: value => categories.includes(value),
    onChoice: () => { manual = true; },
    empty: "没有匹配的类别，请换个关键词或在「类别管理」新增。",
    ambiguous: "匹配到多个类别，请选择一个。",
  });
  return {
    reset() {
      // An existing part can reference a category registered since this page loaded.
      if (input.value && !categories.includes(input.value)) categories.push(input.value);
      manual = false;
      picker.reset(input.value);
    },
    suggest(name) {
      if (manual) return;
      const groups = [...rules].filter(([, endings]) => endings.some(ending => name.endsWith(ending)));
      input.value = groups.length === 1 ? groups[0][0] : "";
    },
    selectedId: () => ids.get(input.value),
    validate: picker.validate,
  };
}
