/* Import preview interactions: bulk conflict actions and per-dataset search. */

document.addEventListener("DOMContentLoaded", () => {
  // Bulk conflict choices for the whole import or a single dataset.
  document.querySelectorAll("[data-bulk-action]").forEach((button) => {
    button.addEventListener("click", () => {
      const scope = button.closest(button.dataset.bulkScope === "form" ? "form" : ".import-preview-dataset");
      if (!scope) return;
      const checked = button.dataset.bulkAction === "use-package";
      scope.querySelectorAll('input[type="checkbox"][data-dataset]:enabled').forEach((checkbox) => {
        checkbox.checked = checked;
      });
    });
  });

  // Per-dataset real-time search on conflict and new/updated rows.
  document.querySelectorAll(".import-preview-search").forEach((input) => {
    input.addEventListener("input", () => {
      const datasetCard = input.closest(".import-preview-dataset");
      if (!datasetCard) return;
      const query = input.value.trim().toLowerCase();
      datasetCard.querySelectorAll("tr[data-search-text]").forEach((row) => {
        const text = (row.dataset.searchText || "").toLowerCase();
        row.hidden = query !== "" && !text.includes(query);
      });
    });
  });
});
