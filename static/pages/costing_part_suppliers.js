import {setupDirectoryForm, refreshDirectoryColumn} from "./costing_part_directory.js";
import {setupPartChoice} from "./costing_part_choice.js";
import {isImeCompositionEvent} from "../components/data_grid_controls.js?v=20261105-1";

const normalize = value => (value || "").normalize("NFKC").replace(/\s+/g, "").toLowerCase();

export function shanghaiDate(now = new Date()) {
  return new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Shanghai"}).format(now);
}

function search(rows, query) {
  const key = normalize(query);
  return rows.filter(row => normalize(row.name).includes(key) || normalize(row.contact).includes(key));
}

export function matchPartSuppliers(suppliers, query) {
  const matches = search(suppliers, query).map(({name, contact, unit_price: price}) => ({
    name, label: name, detail: [contact, price && price + " 元"].filter(Boolean).join(" · "),
  }));
  // A contact can work for several companies. Only the registered heading identifies one.
  const exact = matches.find(row => row.name === query.trim());
  const value = exact?.name ?? (query.trim() && matches.length === 1 ? matches[0].name : undefined);
  return {matches, value};
}

export function setupSupplierFields(form, directory) {
  const field = key => form.elements.namedItem(key);
  let companies = [];
  let quoted = [];

  function picker(key, choices, empty) {
    const input = field(key);
    const selected = () => choices().find(company => company.name === input.value);
    const control = setupPartChoice(input, {
      match: query => matchPartSuppliers(choices(), query),
      registered: () => Boolean(selected()),
      empty,
      ambiguous: "匹配到多个供应商，请选择具体的单位抬头。",
    });
    return {...control, selected};
  }

  const preferred = picker("supplier", () => quoted, "请从该零件已有报价的单位中选择首选供应商。");
  const price = picker("price_supplier", () => companies, "没有匹配的供应商，请换个关键词或新增供应商。");
  form.querySelector("[data-supplier-quick-new]")?.addEventListener("click", () => {
    directory.create(company => {
      // If the old company was renamed in another tab, this newly registered
      // title supersedes its cached title for new quotes only.
      companies = [company, ...companies.filter(row => row.id !== company.id && row.name !== company.name)];
      price.reset(company.name);
      field("unit_price").focus();
    });
  });

  return {
    reset(part, suppliers) {
      companies = suppliers;
      const byId = new Map(companies.map(company => [company.id, company]));
      quoted = (part?.prices || []).filter(row => row.current).map(row => ({
        ...byId.get(row.supplier_id), id: row.supplier_id, name: row.supplier, unit_price: row.unit_price,
      }));
      preferred.reset(part?.supplier || "");
      field("supplier").placeholder = quoted.length ? "输入单位抬头或联系人" : "暂无报价";
    },
    resetPrice(show) {
      price.reset(show ? preferred.selected()?.name || "" : "");
    },
    // Submit the title the user saw as well as the stable ID. A supplier can
    // be renamed before its first quote without changing this part's version.
    apply(payload) {
      let company;
      if (payload.price) {
        if (!price.validate()) return false;
        company = price.selected();
        payload.price.supplier_id = company.id;
        payload.price.supplier = company.name;
      }
      if (!company || !field("preferred").checked) {
        if (quoted.length && !preferred.validate()) return false;
        company = preferred.selected();
      }
      payload.supplier_id = company?.id ?? null;
      payload.supplier = company?.name ?? "";
      return true;
    },
  };
}

export function setupSupplierManagement(requestData, postData) {
  const dialog = document.querySelector("[data-supplier-dialog]");
  if (!dialog) return null;
  const read = async () => (await requestData(dialog.dataset.suppliersUrl)).suppliers;
  const title = dialog.querySelector("[data-supplier-title]");
  const list = dialog.querySelector("[data-supplier-list]");
  const searchBox = list.querySelector("[data-supplier-search]");
  const status = list.querySelector("[data-supplier-status]");
  const grid = list.querySelector("[data-supplier-table]");
  const form = dialog.querySelector("form");
  let rows = [];
  let useNew;
  let revision = 0;
  const edit = setupDirectoryForm(dialog, "supplier", postData, ({supplier}, current, deleted) => {
    if (deleted) {
      rows = rows.filter(row => row.id !== current.id);
      showList("已删除供应商「" + current.name + "」。");
    } else if (useNew) {
      dialog.close();
      useNew(supplier);
    } else if (current && supplier.name !== current.name) {
      dialog.close();
      refreshDirectoryColumn("supplier", current.name, supplier.name);
    } else {
      rows = [supplier, ...rows.filter(row => row.id !== supplier.id)];
      searchBox.value = "";
      showList("已保存「" + supplier.name + "」。");
    }
  });

  function render(message = "") {
    const matches = search(rows, searchBox.value);
    const body = grid.querySelector("tbody");
    body.replaceChildren();
    for (const company of matches) {
      const row = body.insertRow();
      const edit = document.createElement("button");
      edit.type = "button";
      edit.dataset.supplierEdit = String(company.id);
      edit.className = "link-button";
      edit.textContent = company.name;
      edit.addEventListener("click", () => editSupplier(company));
      const usage = document.createElement("small");
      usage.className = "muted-text";
      usage.textContent = company.part_count + " 个零件 · " + company.price_count + " 条报价";
      row.insertCell().append(edit, usage);
      for (const key of ["contact", "phone", "email"]) row.insertCell().textContent = company[key] || "—";
    }
    grid.hidden = !matches.length;
    grid.scrollTop = 0;
    status.textContent = message || (matches.length ? "点击单位抬头可改名、修改联系方式或删除。" :
      rows.length ? "没有符合条件的供应商。" : "暂无供应商。");
  }

  function showList(message) {
    form.hidden = true;
    list.hidden = false;
    title.textContent = "供应商管理";
    render(message);
    searchBox.focus();
  }

  function editSupplier(company) {
    list.hidden = true;
    form.hidden = false;
    title.textContent = company ? "修改供应商「" + company.name + "」" : "新增供应商";
    edit(company, useNew ? "保存并选用" : "保存供应商");
  }

  document.querySelector("[data-supplier-manage]").addEventListener("click", async () => {
    const ticket = ++revision;
    useNew = null;
    rows = [];
    searchBox.value = "";
    list.inert = true;
    showList("正在读取供应商…");
    dialog.showModal();
    try {
      const data = await read();
      if (ticket !== revision || !dialog.open) return;
      rows = data;
      list.inert = false;
      showList();
    } catch (failure) {
      if (ticket === revision) status.textContent = failure.message;
    }
  });
  list.querySelector("[data-supplier-new]").addEventListener("click", () => editSupplier(null));
  searchBox.addEventListener("input", event => { if (!isImeCompositionEvent(event)) render(); });
  searchBox.addEventListener("compositionend", () => render());
  form.querySelector("[data-supplier-cancel]").addEventListener("click", () => useNew ? dialog.close() : showList());
  return {
    read,
    create(onSave) {
      ++revision;
      useNew = onSave;
      dialog.showModal();
      editSupplier(null);
    },
  };
}
