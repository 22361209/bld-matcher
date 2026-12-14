// Review inputs are kept out of normal saves, preview requests and copied records.
export function createMigrationReview(form) {
  const panel = form.querySelector("[data-migration-review]");
  const fields = [...panel.querySelectorAll("input, textarea")];
  const hasInput = () => fields.some(field => field.value.trim());
  const read = (field, length, label) => {
    const value = field.value.trim();
    if ([...value.replace(/\s/gu, "")].length < length) {
      panel.open = true;
      field.focus();
      throw new Error(length > 1 ? `${label}至少需要 ${length} 个非空白字符。` : `请填写${label}。`);
    }
    return value;
  };
  const submission = submitter => {
    if (!submitter?.hasAttribute("data-costing-approve")) return null;
    const rows = {};
    for (const field of panel.querySelectorAll("[data-review-line]")) {
      rows[field.dataset.reviewLine] = read(field, 4, field.getAttribute("aria-label"));
    }
    return {
      rows,
      basis: read(panel.querySelector("[data-review-basis]"), 6, "整单核对依据"),
      scrap_credit: read(panel.querySelector("[data-review-scrap]"), 1, "核对的废料抵减额"),
      net: read(panel.querySelector("[data-review-net]"), 1, "核对的抵减后成本"),
    };
  };
  const showAmounts = result => {
    for (const node of panel.querySelectorAll("[data-review-amount]")) {
      const key = node.dataset.reviewAmount;
      node.textContent = result?.[`${key}_fraction`] ?? result?.[key] ?? "—";
    }
  };
  return {hasInput, submission, showAmounts};
}
