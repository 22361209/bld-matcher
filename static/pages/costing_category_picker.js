import {moveActiveIndex} from "../components/combobox.js";

// One list outside the scrolling grid. Focusing a saved row must never start a new selection.
export function attachCategoryPicker(tbody, candidates, onChoose) {
  const frame = tbody.closest("[data-grid-scroll]");
  const corner = frame.querySelector('th[data-col="row"]');
  const panel = document.createElement("div");
  panel.id = "costing-category-options";
  panel.className = "combobox-dropdown costing-category-options";
  panel.setAttribute("role", "listbox");
  panel.setAttribute("aria-label", "匹配的成本类别");
  panel.hidden = true;
  document.body.append(panel);
  const bind = input => {
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", panel.id);
    input.setAttribute("aria-expanded", "false");
  };
  let search;
  const close = () => {
    if (!search) return;
    search.input.setAttribute("aria-expanded", "false");
    search.input.removeAttribute("aria-activedescendant");
    search = null;
    panel.hidden = true;
    panel.replaceChildren();
  };
  const current = () => search && search.input === document.activeElement && !search.input.disabled &&
    tbody.contains(search.input) && search.query === search.input.value;
  const position = () => {
    if (!current()) return close();
    const box = search.input.getBoundingClientRect();
    const grid = frame.getBoundingClientRect();
    const frozen = corner.getBoundingClientRect();
    if (box.right <= Math.max(0, grid.left, frozen.right) || box.left >= Math.min(innerWidth, grid.right) ||
        box.bottom <= Math.max(0, grid.top, frozen.bottom) ||
        box.top >= Math.min(innerHeight, grid.bottom)) return close();
    const below = innerHeight - box.bottom - 12;
    const above = below < Math.min(220, panel.scrollHeight + 2) && box.top - 12 > below;
    panel.style.maxHeight = Math.min(220, above ? box.top - 12 : below) + "px";
    panel.style.left = Math.max(8, Math.min(box.left, innerWidth - panel.offsetWidth - 8)) + "px";
    panel.style.top = (above ? box.top - panel.offsetHeight - 4 : box.bottom + 4) + "px";
  };
  const highlight = index => {
    panel.children[search.index]?.setAttribute("aria-selected", "false");
    search.index = index;
    const option = panel.children[index];
    option.setAttribute("aria-selected", "true");
    search.input.setAttribute("aria-activedescendant", option.id);
    option.scrollIntoView({block: "nearest"});
  };
  const show = input => {
    close();
    if (input.dataset.itemField !== "category" || input.disabled || input !== document.activeElement) return;
    const names = candidates(input.value);
    if (!names.length) return;
    search = {input, query: input.value, names, index: -1};
    panel.replaceChildren(...names.map((name, index) => {
      const option = document.createElement("button");
      option.type = "button";
      option.tabIndex = -1;
      option.id = panel.id + "-" + index;
      option.className = "combobox-option";
      option.dataset.categoryIndex = index;
      option.setAttribute("role", "option");
      option.setAttribute("aria-selected", "false");
      option.textContent = name;
      return option;
    }));
    input.setAttribute("aria-expanded", "true");
    panel.hidden = false;
    panel.scrollTop = 0;
    position();
    if (search && names.length === 1) highlight(0);
  };
  const choose = index => {
    if (!current() || !search.names[index]) return close();
    const {input, names} = search;
    close();
    onChoose(input, names[index]);
  };
  tbody.addEventListener("compositionstart", close);
  tbody.addEventListener("compositionend", ({target}) => show(target));
  tbody.addEventListener("input", event => event.isComposing ? close() : show(event.target));
  tbody.addEventListener("focusout", close);
  tbody.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.altKey ||
        event.ctrlKey || event.metaKey || search?.input !== event.target) return;
    if (!current()) return close();
    if (event.key === "Escape") {
      event.preventDefault();
      close();
    } else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      event.preventDefault();
      highlight(moveActiveIndex(search.index, event.key === "ArrowDown" ? 1 : -1, search.names.length));
    } else if ((event.key === "Tab" || event.key === "Enter") && search.index >= 0) {
      // Keep the editor's normal navigation. Multiple matches require an explicit choice.
      choose(search.index);
    }
  });
  panel.addEventListener("mousedown", event => event.preventDefault());
  panel.addEventListener("click", event => {
    const option = event.target.closest("[data-category-index]");
    if (option && panel.contains(option)) choose(Number(option.dataset.categoryIndex));
  });
  window.addEventListener("resize", position);
  window.addEventListener("scroll", position, true);
  return {bind, close};
}
