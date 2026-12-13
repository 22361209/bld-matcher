import {moveActiveIndex} from "../components/combobox.js";
import {isImeCompositionEvent} from "../components/data_grid_controls.js?v=20261105-1";

// Choose from the registered entries. A visible search term is never itself a saved value.
export function setupPartChoice(input, {match, registered, onChoice, empty, ambiguous}) {
  const panel = document.getElementById(input.getAttribute("aria-controls"));
  let matches = [];
  let active = -1;
  let original = "";

  function close() {
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    active = -1;
  }

  function highlight(index) {
    active = index;
    for (const [i, row] of Array.from(panel.children).entries()) {
      row.classList.toggle("active", i === active);
      row.setAttribute("aria-selected", String(i === active));
    }
    const selected = panel.children[active];
    if (selected) {
      input.setAttribute("aria-activedescendant", selected.id);
      selected.scrollIntoView({block: "nearest"});
    } else input.removeAttribute("aria-activedescendant");
  }

  function show(all = false) {
    const result = match(all ? "" : input.value);
    matches = result.matches;
    panel.replaceChildren();
    for (const [index, match] of matches.entries()) {
      const row = document.createElement("div");
      row.className = "combobox-option";
      row.id = panel.id + "-" + index;
      row.setAttribute("role", "option");
      row.textContent = match.label;
      if (match.detail) {
        const detail = document.createElement("span");
        detail.className = "combobox-option-detail";
        detail.textContent = match.detail;
        row.append(detail);
      }
      row.addEventListener("click", () => choose(match.name));
      panel.append(row);
    }
    if (!matches.length) {
      const note = document.createElement("div");
      note.className = "combobox-empty";
      note.setAttribute("role", "status");
      note.textContent = empty;
      panel.append(note);
    }
    panel.hidden = false;
    input.setAttribute("aria-expanded", "true");
    highlight(!all && input.value.trim() ? matches.findIndex(m => m.name === result.value) : -1);
  }

  function choose(name) {
    input.value = original = name;
    onChoice?.();
    input.setCustomValidity("");
    close();
  }

  function validate() {
    const result = match(input.value);
    if (result.value !== undefined) {
      input.value = result.value;
      input.setCustomValidity("");
      return true;
    }
    input.setCustomValidity(result.matches.length ? ambiguous : empty);
    return false;
  }

  panel.addEventListener("mousedown", event => event.preventDefault());
  input.addEventListener("focus", () => {
    original = input.value;
    input.select();
    show(registered(input.value));
  });
  input.addEventListener("click", () => {
    if (panel.hidden) show(registered(input.value));
  });
  input.addEventListener("input", event => {
    input.setCustomValidity("");
    if (isImeCompositionEvent(event)) close();
    else show();
  });
  input.addEventListener("compositionend", () => { if (input === document.activeElement) show(); });
  input.addEventListener("keydown", event => {
    if (isImeCompositionEvent(event)) return;
    if (event.key === "Escape" && !panel.hidden) {
      event.preventDefault();
      event.stopPropagation();
      input.value = original;
      input.setCustomValidity("");
      close();
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (panel.hidden) show(true);
      highlight(moveActiveIndex(active, event.key === "ArrowDown" ? 1 : -1, matches.length));
    } else if (event.key === "Enter" || event.key === "Tab") {
      if (event.key === "Enter") event.preventDefault();
      if (active >= 0) choose(matches[active].name);
      else if (event.key === "Enter" && !validate()) input.reportValidity();
    }
  });
  input.addEventListener("blur", () => {
    if (input.value !== original) onChoice?.();
    validate();
    close();
  });

  return {
    reset(value) {
      input.value = original = value;
      input.setCustomValidity("");
      close();
    },
    validate: () => validate() || input.reportValidity(),
  };
}
