import {costQuantityLabel} from "./costing_numbers.js";

export function createScrapSummary(form, format) {
  const update = (calculated) => {
    const known = calculated.scrap_known_weight;
    const knownText = known == null ? "—" : format(known);
    form.querySelector("[data-scrap-weight]").textContent = knownText;
    form.querySelector("[data-scrap-complete]").textContent = calculated.scrap_complete === false && calculated.scrap_known_amount != null ? `已知片件小计 ${format(calculated.scrap_known_amount)} 元` : "";
    const actual = form.elements.namedItem("scrap_credit_override");
    const needsCredit = calculated.credit_required && actual.value === "";
    actual.placeholder = needsCredit ? "请手填" : "自动跟随";
    form.querySelector("[data-scrap-applied]").textContent = needsCredit ? "请填写整单实际抵减额，确认无抵减时填 0。" :
      calculated.scrap_credit == null ? "自制冲压件仅缺净重时，可手填整单实际抵减额，无抵减填 0。" :
      actual.value === "" ? `自动采用 ${format(calculated.scrap_credit)} 元/件。` : `手动采用 ${format(calculated.scrap_credit)} 元/件。`;
    const container = form.querySelector("[data-linked-scrap]");
    container.replaceChildren();
    const lines = calculated.items.filter((item) => item.weight_source?.kind === "stamping" || item.scrap_expected);
    if (!lines.length) return;
    const table = document.createElement("table"); table.className = "data-table costing-scrap-table";
    table.createCaption().textContent = "本单冲压件废料";
    const head = table.createTHead().insertRow();
    for (const label of ["项目 / 编码", "毛重 kg", "净重 kg", "单片废料 kg", "用量", "本行废料 kg"]) {
      const th = document.createElement("th"); th.scope = "col"; th.textContent = label; head.append(th);
    }
    const body = table.createTBody();
    for (const item of lines) {
      const row = body.insertRow();
      const src = item.weight_source;
      row.insertCell().textContent = [item.name, item.product_code].filter(Boolean).join(" · ");
      for (const [index, value] of [src?.gross_weight, src?.net_weight, item.scrap_weight, item.quantity ?? "1", item.scrap_total_weight].entries()) {
        row.insertCell().textContent = (index === 3 ? costQuantityLabel : format)(value, "待补");
      }
    }
    const scroll = document.createElement("div"); scroll.className = "data-table-scroll"; scroll.append(table); container.append(scroll);
  };
  return {update};
}
