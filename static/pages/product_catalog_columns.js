const tableColumns = (table) => Array.from(table?.tHead?.rows[0]?.cells || [])
  .filter(heading => heading.dataset.col && heading.dataset.col !== "actions");

export const productColumnKeys = (table) => tableColumns(table).map(heading => heading.dataset.col);

export function setupProductColumnVisibility(control) {
  if (!control) return () => {};
  const options = control.querySelector("[data-product-column-options]");
  const reset = control.querySelector("[data-product-columns-reset]");
  let hidden = new Set();
  let storageKey = "";
  let currentTable = null;

  const applyVisibility = () => {
    if (!currentTable) return;
    for (const column of currentTable.querySelectorAll("[data-col]")) {
      column.hidden = hidden.has(column.dataset.col);
    }
    currentTable.closest("[data-resizable-grid]")?.dispatchEvent(new Event("bld:column-visibility"));
  };

  const saveChoice = () => {
    try {
      localStorage.setItem(storageKey, JSON.stringify([...hidden]));
    } catch {
      // Keep the current choice in memory even when the browser disables storage.
    }
    applyVisibility();
  };

  options.addEventListener("change", (event) => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement)) return;
    if (input.checked) hidden.delete(input.value);
    else hidden.add(input.value);
    saveChoice();
  });
  reset.addEventListener("click", () => {
    hidden.clear();
    options.querySelectorAll("input").forEach(input => { input.checked = true; });
    saveChoice();
  });

  return (table) => {
    currentTable = table;
    if (!table) {
      control.hidden = true;
      return;
    }
    const key = `bld.products.hidden-columns.v1.u${table.dataset.columnStorageScope || "guest"}`;
    const headings = tableColumns(table).filter(heading => heading.dataset.col !== "bld");
    const available = new Set(headings.map(heading => heading.dataset.col));
    if (key !== storageKey) {
      storageKey = key;
      hidden = new Set();
      try {
        const saved = JSON.parse(localStorage.getItem(storageKey) || "[]");
        if (Array.isArray(saved)) hidden = new Set(saved.filter(value => available.has(value)));
      } catch {
        // A disabled storage API or invalid preference should not prevent using the catalog.
      }
    }
    const focusedOption = options.contains(document.activeElement) ? document.activeElement.value : "";
    options.querySelectorAll("[data-product-column-group]").forEach(group => {
      const isPackaging = group.dataset.productColumnGroup === "packaging";
      group.replaceChildren(...headings.filter(heading => (
        heading.hasAttribute("data-product-packaging-col") === isPackaging
      )).map(heading => {
        const label = document.createElement("label");
        label.className = "data-grid-filter-option";
        const input = document.createElement("input");
        const text = document.createElement("span");
        input.type = "checkbox";
        input.value = heading.dataset.col;
        input.checked = !hidden.has(input.value);
        const headingLabel = heading.querySelector("[data-column-label]")?.dataset.columnLabel || input.value;
        text.textContent = isPackaging ? headingLabel.split("（", 1)[0] : headingLabel;
        label.append(input, text);
        return label;
      }));
    });
    if (focusedOption) Array.from(options.querySelectorAll("input")).find(input => input.value === focusedOption)?.focus();
    control.hidden = false;
    applyVisibility();
  };
}
