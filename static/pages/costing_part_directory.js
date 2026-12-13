// Keep an active column selection attached to the renamed entry. Leading
// underscores are escaped by the parts grid so they cannot mean an empty cell.
export function refreshDirectoryColumn(key, before, after) {
  const url = new URL(window.location.href);
  const column = "cf_" + key;
  const selected = url.searchParams.getAll(column);
  const encode = value => value.startsWith("_") ? "_" + value : value;
  if (before && before !== after && selected.includes(encode(before))) {
    url.searchParams.delete(column);
    selected.forEach(value => url.searchParams.append(column, value === encode(before) ? encode(after) : value));
    window.location.replace(url.href);
  } else window.location.reload();
}

export function setupDirectoryForm(dialog, kind, postData, onSaved) {
  const supplier = kind === "supplier";
  const label = supplier ? "供应商" : "类别";
  const keys = supplier ? ["name", "contact", "phone", "email"] : ["name"];
  const form = dialog.querySelector("form");
  const field = key => form.elements.namedItem(key);
  const usage = form.querySelector("[data-directory-usage]");
  const save = form.querySelector(supplier ? "[data-supplier-save]" : "[data-category-add]");
  const confirm = form.querySelector("[data-" + kind + "-confirm]");
  const remove = form.querySelector("[data-" + kind + "-delete]");
  const confirmation = document.getElementById("global-confirm-dialog");
  const error = form.querySelector("[data-" + kind + "-error]");
  let current;
  let pending;
  let saving = false;

  function clearWarning() {
    pending = null;
    error.hidden = confirm.hidden = true;
    save.hidden = save.disabled = false;
  }

  function edit(record, action) {
    current = record;
    clearWarning();
    for (const key of keys) field(key).value = record?.[key] || "";
    save.textContent = action;
    confirm.textContent = record ? "仍要改名" : "仍要新增";
    remove.hidden = usage.hidden = !record;
    remove.disabled = true;
    if (record) {
      const linked = record.part_count > 0 || record.price_count > 0;
      const counts = record.part_count + " 个零件" + (supplier ? "、" + record.price_count + " 条报价" : "");
      const impact = supplier ? "改名后仍保留报价时的单位抬头。" : "改名将同步更新关联零件的类别。";
      usage.textContent = linked ? "已关联 " + counts + "，不能删除。" + impact : "尚未使用，可以删除。";
      remove.disabled = linked;
      remove.dataset.confirm = "确认删除" + label + "「" + record.name + "」？该" + label + "尚未使用，删除后无法恢复。";
    }
    field("name").focus();
  }

  async function submit(payload, deleting = false) {
    if (saving) return;
    saving = dialog.inert = true;
    const button = deleting ? remove : pending ? confirm : save;
    const previous = button.textContent;
    button.textContent = deleting ? "删除中…" : "保存中…";
    let result;
    try {
      result = await postData(form, payload, deleting ? remove.formAction : form.action);
    } catch (failure) {
      clearWarning();
      error.querySelector("span").textContent = failure.message;
      const similar = failure.similar || [];
      const names = error.querySelector("ul");
      names.replaceChildren();
      for (const name of similar) {
        const entry = document.createElement("li");
        entry.textContent = name;
        names.append(entry);
      }
      if (similar.length) {
        pending = {...payload, confirmed_similar: similar};
        save.hidden = save.disabled = true;
        confirm.hidden = false;
      }
      error.hidden = false;
    } finally {
      saving = dialog.inert = false;
      button.textContent = previous;
    }
    if (result) onSaved(result, current, deleting);
    else field("name").focus();
  }

  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.querySelector("[data-" + kind + "-close]").addEventListener("click", () => { if (!saving) dialog.close(); });
  form.addEventListener("input", clearWarning);
  // Native Escape keeps the dialog's previous returnValue. A new removal
  // must never reuse a previous confirmation in this still-open directory.
  remove.addEventListener("click", () => {
    confirmation.returnValue = "";
  });
  // The global data-confirm handler prevents the first submit and resubmits
  // with the same button only after the user confirms the original name.
  document.addEventListener("submit", event => {
    if (event.target !== form || event.defaultPrevented) return;
    event.preventDefault();
    if (saving || form.hidden || !dialog.open) return;
    const identity = current ? {id: current.id, version: current.version} : {};
    if (event.submitter === remove) {
      if (current && !remove.disabled && confirmation.returnValue === "confirm") {
        confirmation.returnValue = "";
        submit(identity, true);
      }
    } else if (!pending) {
      const values = Object.fromEntries(keys.map(key => [key, field(key).value.trim()]));
      submit({...identity, ...values});
    }
  });
  confirm.addEventListener("click", () => {
    if (pending && keys.every(key => pending[key] === field(key).value.trim())) submit(pending);
  });
  return edit;
}
