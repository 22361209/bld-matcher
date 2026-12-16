import { bindOptionDrag, changesFor, checkDraft, optionSummary, reorder } from "./product_option_draft.js?v=20261216-1";

function setupEditor(root) {
  const get = (selector) => root.querySelector(selector);
  const kind = root.dataset.kind;
  const body = get("tbody");
  const save = get("[data-save]");
  const submit = save.querySelector("[type=submit]");
  const feedback = get("[data-feedback]");
  const undo = get("[data-undo]");
  const redo = get("[data-redo]");
  const template = get("[data-row-template]");
  const lookup = get("[data-locate]");
  const dialog = document.querySelector("[data-row-dialog]");
  const review = document.querySelector("[data-review]");
  const data = JSON.parse(root.dataset.options);
  const initial = (snapshot) => snapshot.rows.filter((r) => r.kind === kind && !r.merged_into);
  let snapshot = data;
  let base = initial(snapshot);
  let draft = base;
  let visible = [];
  const history = [];
  const forward = [];
  let editing = null;
  let saving = false;
  let lastFound = -1;
  const dirty = () => base.length !== draft.length || draft.some((row, i) => {
    const old = base[i];
    return row.id !== old.id || row.en !== old.en || row.zh !== old.zh || row.active !== old.active
      || row.merged_into || row.confirm_translation;
  });
  const current = (node) => visible[node.closest("tr").sectionRowIndex];
  const message = (text, error = false) => {
    feedback.setAttribute("role", error ? "alert" : "status");
    feedback.textContent = text;
  };
  const update = () => {
    undo.disabled = history.length === 0;
    redo.disabled = forward.length === 0;
    submit.disabled = !dirty();
    message(submit.disabled ? "改名会更新关联产品的显示和后续导出。" : "有未保存的更改");
  };
  const show = (index, selector) => {
    const target = body.rows[index]?.querySelector(selector);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView({ block: "nearest" });
    target?.select?.();
  };
  const highlight = (tr, row) => {
    const old = base.find((r) => r.id === row.id);
    tr.classList.toggle("option-modified", !old || old.zh !== row.zh || old.en !== row.en
      || old.active !== row.active || Boolean(row.confirm_translation));
  };
  const draw = () => {
    editing = null;
    visible = draft.filter((r) => !r.merged_into);
    get("[data-empty]").hidden = visible.length !== 0;
    get("a[aria-current] span").textContent = visible.length;
    const fragment = document.createDocumentFragment();
    visible.forEach((row, index) => {
      const tr = template.content.firstElementChild.cloneNode(true);
      const number = index + 1;
      const position = tr.querySelector("[data-position]");
      position.textContent = number;
      position.setAttribute("aria-label", "第 " + number + " 项，移到指定位置");
      tr.querySelector("[data-more]").setAttribute("aria-label", "调整第 " + number + " 项");
      tr.querySelector("[data-usage]").textContent = row.usage_count;
      tr.querySelector("[data-inactive]").hidden = row.active;
      for (const input of tr.querySelectorAll("[data-field]")) {
        input.value = row[input.dataset.field];
        input.title = input.value;
        input.setAttribute("aria-label", "第 " + number + " 项" + input.getAttribute("aria-label"));
      }
      if (row.conflicts.length) {
        tr.querySelector("[data-conflicts]").hidden = false;
        tr.querySelector("[data-conflict-list]").textContent = "旧译名 " + row.conflicts
          .map((item) => item.zh + "（" + item.count + "）").join("、");
        tr.querySelector("[data-confirm-translation]").checked = Boolean(row.confirm_translation);
      }
      highlight(tr, row);
      fragment.append(tr);
    });
    body.replaceChildren(fragment);
    update();
  };
  const change = (next, input = null) => {
    if (saving) return;
    // Treat typing in one cell as a single undo step, including IME composition.
    if (!input || editing !== input) history.push(draft);
    editing = input;
    forward.length = 0;
    draft = next;
    if (input) update();
    else draw();
  };
  const replace = (row, edits) => draft.map((r) => r === row ? { ...r, ...edits } : r);
  const recall = (from, to) => {
    if (!from.length || saving) return;
    to.push(draft);
    draft = from.pop();
    draw();
  };
  undo.addEventListener("click", () => recall(history, forward));
  redo.addEventListener("click", () => recall(forward, history));
  get("[data-add]").addEventListener("click", () => {
    change([...draft, { id: null, en: "", zh: "", active: true, conflicts: [], usage_count: 0 }]);
    show(visible.length - 1, "[data-field=en]");
  });
  body.addEventListener("focusout", () => { editing = null; });
  body.addEventListener("input", (event) => {
    const input = event.target;
    const row = current(input);
    if (input.hasAttribute("data-confirm-translation")) {
      change(replace(row, { confirm_translation: input.checked }));
      show(visible.findIndex((r) => r.id === row.id), "[data-confirm-translation]");
    } else if (input.dataset.field) {
      const index = input.closest("tr").sectionRowIndex;
      const next = replace(row, { [input.dataset.field]: input.value });
      visible[index] = next[draft.indexOf(row)];
      change(next, input);
      input.title = input.value;
      highlight(input.closest("tr"), visible[index]);
    }
  });
  body.addEventListener("keydown", (event) => {
    const field = event.target.dataset.field;
    if (!field || event.isComposing || event.keyCode === 229) return;
    const index = event.target.closest("tr").sectionRowIndex;
    if (event.key === "Escape" && editing) {
      recall(history, forward);
      show(index, "[data-field=" + field + "]");
    } else if (event.key === "Enter") {
      const next = index + Number(field === "zh");
      if (next < visible.length) {
        event.preventDefault();
        show(next, field === "en" ? "[data-field=zh]" : "[data-field=en]");
      }
    }
  });
  const move = (from, to) => {
    if (from === to || !visible[from] || !visible[to]) return;
    change(reorder(draft, draft.indexOf(visible[from]), draft.indexOf(visible[to])));
    show(to, "[data-grip]");
    message("已移到第 " + (to + 1) + " 位，待保存。");
  };
  bindOptionDrag(get("[data-scroll]"), move);

  for (const panel of [dialog, review]) {
    panel.querySelectorAll("[data-close]").forEach((button) => button.addEventListener("click", () => panel.close()));
  }
  const action = (selector) => dialog.querySelector(selector);
  const rank = action("[data-move] input");
  const select = action("select");
  let selected;
  body.addEventListener("click", (event) => {
    if (!event.target.closest("[data-position], [data-more]")) return;
    selected = current(event.target);
    const incoming = (source) => selected.id && source.some((r) => r.merged_into === selected.id);
    const used = selected.usage_count || incoming(snapshot.rows) || incoming(draft);
    const pendingTarget = incoming(draft);
    action("[data-subject]").textContent = optionSummary(selected) + "（关联 " + selected.usage_count + " 个产品）";
    rank.max = visible.length;
    rank.value = visible.indexOf(selected) + 1;
    action("[data-top]").disabled = rank.value === "1";
    action("[data-bottom]").disabled = rank.value === rank.max;
    action("[data-remove]").disabled = Boolean(used);
    action("[data-used]").hidden = !used;
    action("[data-toggle]").textContent = selected.active ? "停用" : "启用";
    action("[data-toggle]").disabled = Boolean(pendingTarget);
    const targets = visible.filter((r) => r !== selected && r.id && r.active
      && (!r.conflicts.length || r.confirm_translation));
    action("[data-merge]").hidden = !selected.id || !targets.length || Boolean(pendingTarget);
    select.replaceChildren(new Option("选择保留的选项", ""), ...targets.map((r) => new Option(optionSummary(r), r.id)));
    dialog.showModal();
    rank.focus();
    rank.select();
  });
  const reposition = (to) => {
    dialog.close();
    move(visible.indexOf(selected), to);
  };
  action("[data-top]").addEventListener("click", () => reposition(0));
  action("[data-bottom]").addEventListener("click", () => reposition(visible.length - 1));
  action("[data-move]").addEventListener("submit", (event) => {
    event.preventDefault();
    reposition(rank.valueAsNumber - 1);
  });
  const changeSelected = (next) => {
    const index = visible.indexOf(selected);
    dialog.close();
    change(next);
    show(Math.min(index, visible.length - 1), "[data-more]");
  };
  action("[data-merge]").addEventListener("submit", (event) => {
    event.preventDefault();
    changeSelected(replace(selected, { merged_into: Number(select.value), confirm_translation: true, active: false }));
  });
  action("[data-remove]").addEventListener("click", () => changeSelected(draft.filter((r) => r !== selected)));
  action("[data-toggle]").addEventListener("click", () => changeSelected(replace(selected, { active: !selected.active })));

  const query = lookup.querySelector("input");
  query.addEventListener("input", () => { lastFound = -1; });
  lookup.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = query.value.trim().toLowerCase();
    if (!text) return query.focus();
    for (let i = 1; i <= visible.length; i++) {
      const index = (lastFound + i) % visible.length;
      const field = ["en", "zh"].find((key) => visible[index][key].toLowerCase().includes(text));
      if (field) {
        lastFound = index;
        show(index, "[data-field=" + field + "]");
        update();
        return;
      }
    }
    message("未找到匹配项。", true);
  });
  window.addEventListener("beforeunload", (event) => {
    if (!dirty()) return;
    event.preventDefault();
    event.returnValue = true;
  });

  const persist = async () => {
    if (saving) return;
    saving = true;
    root.inert = true;
    root.setAttribute("aria-busy", "true");
    message("正在保存…");
    const payload = new FormData(save);
    const { values, deleted } = changesFor(base, draft);
    payload.set("revision", snapshot.revision);
    payload.set("rows", JSON.stringify(values));
    payload.set("deleted_ids", JSON.stringify(deleted));
    try {
      const response = await fetch(save.action, {
        method: "POST", headers: { Accept: "application/json" }, mode: "same-origin", body: payload,
      });
      const result = await response.json();
      if (!response.ok || !result.ok) {
        message((result.error || "无法保存。") + " 本次修改已保留。", true);
        return;
      }
      snapshot = result.option_data;
      base = initial(snapshot);
      draft = base;
      history.length = forward.length = 0;
      draw();
      message("更改已保存。");
    } catch {
      message("无法确认保存结果，编辑内容已保留。请在新窗口核对后再试。", true);
    } finally {
      root.removeAttribute("aria-busy");
      root.inert = false;
      saving = false;
    }
  };
  save.addEventListener("submit", (event) => {
    event.preventDefault();
    if (saving || !dirty()) return;
    const invalid = checkDraft(base, draft, kind);
    if (invalid) {
      const [row, field, error] = invalid;
      show(visible.indexOf(row), "[data-field=" + field + "]");
      message(error, true);
      return;
    }
    const { impacts } = changesFor(base, draft);
    if (!impacts.length) return persist();
    review.querySelector("[data-impact]").replaceChildren(...impacts.map((text) => {
      const item = document.createElement("li");
      item.textContent = text;
      return item;
    }));
    review.showModal();
  });
  review.querySelector("[data-commit]").addEventListener("click", () => {
    review.close();
    persist();
  });
  draw();
}

if (document.body.dataset.page === "admin.product_options") setupEditor(document.querySelector("[data-option-editor]"));
