// Only existing unmerged rows are included in a category edit. Missing rows require
// a separate explicit deletion list; aliases never disappear when sorting.
export function optionSummary(row) {
  return [row.en.trim(), row.zh.trim()].filter(Boolean).join(" / ") || "未命名";
}

export function reorder(rows, from, to) {
  const result = rows.slice();
  const [row] = result.splice(from, 1);
  result.splice(to, 0, row);
  return result;
}

export function changesFor(base, rows) {
  const current = new Map(rows.map((row) => [row.id, row]));
  const impacts = [];
  const deleted = [];
  for (const old of base) {
    const row = current.get(old.id);
    const translations = (old.conflicts || []).map((item) => item.zh + " × " + item.count).join("、");
    const subject = optionSummary(old) + "（关联 " + old.usage_count + " 个产品）"
      + (translations ? "旧译名 " + translations : "");
    if (!row) {
      deleted.push(old.id);
      impacts.push("删除 " + subject);
    } else if (row.merged_into) {
      impacts.push("合并 " + subject + " → " + optionSummary(current.get(row.merged_into)));
    } else {
      if (row.en !== old.en || row.zh !== old.zh || row.confirm_translation) {
        impacts.push((row.confirm_translation ? "统一译名 " : "改名 ") + subject + " → " + optionSummary(row));
      }
      if (row.active !== old.active) impacts.push((row.active ? "启用 " : "停用 ") + subject);
    }
  }
  const values = rows.map(({ id, active, en, zh, merged_into, confirm_translation }) => ({
    id, active, en: en.trim(), zh: zh.trim(),
    ...(merged_into && { merged_into }), ...(confirm_translation && { confirm_translation }),
  }));
  return { impacts, deleted, values };
}

export function checkDraft(base, rows, kind) {
  const previous = new Map(base.map((row) => [row.id, row]));
  for (const row of rows) {
    if (row.merged_into) continue;
    const old = previous.get(row.id);
    if (kind !== "product_status" && !row.en.trim()) return [row, "en", "请填写英文。"];
    if (kind === "product_status" && !row.zh.trim() && (!old || old.zh || !row.en.trim())) {
      return [row, "zh", "请填写中文状态。"];
    }
    if (row.conflicts.length && old.zh !== row.zh.trim() && !row.confirm_translation) {
      return [row, "zh", "请核对旧译名并勾选统一，或保留原来的中文。"];
    }
    if (row.confirm_translation && !row.zh.trim()) return [row, "zh", "请先填写统一的中文名。"];
  }
  return null;
}

// Pointer, keyboard and the position dialog all use the same final row index.
export function bindOptionDrag(viewport, move) {
  let drag;
  function preview(y) {
    const bounds = viewport.getBoundingClientRect();
    const row = drag.nodes.findLast((el) => el.getBoundingClientRect().top <= y) || drag.nodes[0];
    if (row !== drag.target) {
      drag.target?.classList.remove("option-before", "option-after");
      drag.target = row;
      if (row !== drag.origin) {
        row.classList.add(row.sectionRowIndex < drag.origin.sectionRowIndex ? "option-before" : "option-after");
      }
    }
    const amount = y < bounds.top + 44 ? -9 : y > bounds.bottom - 36 ? 9 : 0;
    cancelAnimationFrame(drag.frame);
    if (amount) {
      drag.frame = requestAnimationFrame(() => {
        const before = viewport.scrollTop;
        viewport.scrollTop += amount;
        if (viewport.scrollTop !== before) preview(y);
      });
    }
  }
  function end(commit) {
    if (!drag) return;
    const { grip, pointer, origin, target, frame } = drag;
    drag = null;
    if (grip.hasPointerCapture(pointer)) grip.releasePointerCapture(pointer);
    cancelAnimationFrame(frame);
    origin.classList.remove("option-dragging");
    target?.classList.remove("option-before", "option-after");
    if (commit && target && target !== origin) move(origin.sectionRowIndex, target.sectionRowIndex);
  }
  viewport.addEventListener("pointerdown", (event) => {
    const grip = event.target.closest("[data-grip]");
    if (drag || !grip || !event.isPrimary || event.button !== 0) return;
    const origin = grip.closest("tr");
    grip.setPointerCapture(event.pointerId);
    drag = { pointer: event.pointerId, grip, origin, nodes: Array.from(origin.parentNode.rows) };
    origin.classList.add("option-dragging");
  });
  viewport.addEventListener("pointermove", (event) => {
    if (drag && event.pointerId === drag.pointer) preview(event.clientY);
  });
  viewport.addEventListener("pointerup", (event) => {
    if (!drag || event.pointerId !== drag.pointer) return;
    preview(event.clientY);
    end(true);
  });
  for (const name of ["pointercancel", "lostpointercapture"]) {
    viewport.addEventListener(name, (event) => { if (event.pointerId === drag?.pointer) end(false); });
  }
  window.addEventListener("blur", () => end(false));
  viewport.addEventListener("keydown", (event) => {
    if (drag) {
      if (event.key === "Escape") end(false);
      event.preventDefault();
      return;
    }
    if (!event.target.matches("[data-grip]")) return;
    const row = event.target.closest("tr");
    const index = row.sectionRowIndex;
    const last = row.parentNode.rows.length - 1;
    const to = { ArrowUp: Math.max(index - 1, 0), ArrowDown: Math.min(index + 1, last), Home: 0, End: last }[event.key];
    if (Number.isInteger(to)) {
      event.preventDefault();
      move(index, to);
    }
  });
}
