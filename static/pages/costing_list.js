import { setupDataGridControls } from "../components/data_grid_controls.js?v=20261105-1";

if (document.body.dataset.page === "costing.list") {
  const table = document.querySelector("#costing-table");
  const query = document.querySelector("[data-costing-list-form] input[name=q]");
  const columns = [...table.querySelectorAll("thead th[data-col]")].map(heading => heading.dataset.col);
  const filterParams = columns.filter(key => key !== "actions").map(key => `cf_${key}`);
  const allowed = new Set(["q", "sort", ...filterParams]);

  setupDataGridControls(table, {
    columns, storagePrefix: "bld.costing", resultsHash: "costing-results",
    filterPortal: table.closest("[data-resizable-grid]"),
    resetFilterParams: filterParams,
    navigate: target => {
      const url = new URL(target, window.location.href);
      for (const name of [...url.searchParams.keys()]) {
        if (!allowed.has(name)) url.searchParams.delete(name);
      }
      if (query.value.trim()) url.searchParams.set("q", query.value.trim());
      else url.searchParams.delete("q");
      window.location.assign(url);
    },
  });
}
