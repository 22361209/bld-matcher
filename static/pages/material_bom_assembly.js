import {rowActionButton} from "../components/row_action_button.js";

const key = value => value.trim().toLowerCase();
const specKey = value => key(value).replace(/[\s×x*＊/／\\－—-]+/g, '×');
const PAGE_SIZE = 6;

export function bomPartCatalog(options) {
  const catalog = new Map();
  for (const option of options) {
    const code = option.value;
    const {name, kind, spec, weight, reference} = option.dataset;
    const existing = catalog.get(key(code));
    // An existing BOM reference retains its role and does not need to be created again.
    if (existing && reference) {
      if (['焊接管', '焊接座管', '轴类'].includes(existing.kind)) existing.spec = spec;
      continue;
    }
    catalog.set(key(code), {code, name, kind, spec, weight, reference: reference === '1'});
  }
  return catalog;
}

export function findBomParts(catalog, query, excluded) {
  const term = key(query);
  if (!term || excluded.has(term)) return [];
  const exact = catalog.get(term);
  if (exact) return [exact];
  const prefix = [];
  const other = [];
  const dimensions = specKey(query);
  for (const [code, part] of catalog) {
    if (excluded.has(code)) continue;
    if (code.startsWith(term)) prefix.push(part);
    else if (code.includes(term) || key(part.name).includes(term) || specKey(part.spec).includes(dimensions)) {
      other.push(part);
    }
  }
  return prefix.concat(other);
}

export function guardAssemblyExit(page, form, creator, save) {
  const view = page.ownerDocument.defaultView;
  const dialog = page.querySelector('[data-bom-leave-dialog]');
  const back = form.querySelector('[data-bom-back]');
  const listUrl = back.origin + back.pathname;
  const isDraft = !form.elements.namedItem('revision');
  // Preserve repeated child fields and partially entered numeric input.
  const snapshot = () => JSON.stringify(Array.from(form.querySelectorAll('input[name]'), input =>
    [input.name, input.value, input.validity.badInput]));
  const initial = snapshot();
  const changed = () => !creator.hidden || snapshot() !== initial;
  let destination = back.href;
  let discarding = false;

  page.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest('a[href]');
    if (!link || (link !== back && link.href !== listUrl) || (link.target && link.target !== '_self')) return;
    if (!save.disabled && !isDraft && !changed()) return;
    event.preventDefault();
    if (save.disabled || dialog.open) return;
    destination = link.href;
    dialog.showModal();
  });
  dialog.querySelector('[data-bom-continue]').addEventListener('click', () => dialog.close());
  dialog.querySelector('[data-bom-discard]').addEventListener('click', () => {
    discarding = true;
    dialog.close();
    view.location.assign(destination);
  });
  view.addEventListener('beforeunload', event => {
    // The save button is disabled only after validation and the shared save confirmation.
    if (discarding || save.disabled || !changed()) return;
    event.preventDefault();
    event.returnValue = '';
  });
  view.addEventListener('pageshow', event => {
    if (event.persisted && (discarding || save.disabled)) view.location.reload();
  });
}

function numberRow(row, number, code) {
  const controls = row.querySelector('.bom-row-controls');
  const label = controls.querySelector('[data-bom-row-number]');
  const value = String(number).padStart(2, '0');
  if (label.textContent === value && controls.querySelector('button')) return;
  label.textContent = value;
  const insert = rowActionButton('+', `在第 ${number} 行下方插入一行`);
  insert.dataset.bomInsertRow = '';
  const remove = rowActionButton('−', `移除第 ${number} 行${code ? ' ' + code : ''}`);
  remove.dataset.bomRemoveRow = '';
  controls.replaceChildren(label, insert, remove);
}

export function setupAssemblyEditor(page) {
  const form = page.querySelector('[data-bom-assembly-form]');
  if (!form) return;
  const rows = form.querySelector('[data-bom-child-rows]');
  const template = page.querySelector('[data-bom-child-template]');
  const save = form.querySelector('button[type="submit"]');
  const master = form.elements.namedItem('code');
  const catalog = bomPartCatalog(page.querySelectorAll('#bom-child-codes option'));
  const emptyRow = rows.querySelector('[data-bom-entry-row]').cloneNode(true);
  // Match the visible columns so a wide entry cell cannot create extra tracks on mobile.
  const header = rows.closest('table').tHead.rows[0];
  function fitEntryCells() {
    const span = Array.from(header.cells).filter(cell => cell.offsetWidth).length - 1;
    if (span < 1 || span === emptyRow.cells[1].colSpan) return;
    emptyRow.cells[1].colSpan = span;
    for (const cell of rows.querySelectorAll('[data-bom-entry-row] td[colspan]')) cell.colSpan = span;
  }
  new ResizeObserver(fitEntryCells).observe(header);
  fitEntryCells();
  let search = rows.querySelector('[data-bom-find-child]');
  const tools = page.querySelector('[data-bom-tools]');
  const suggestions = tools.querySelector('[data-bom-suggestions]');
  const keys = tools.querySelector('.bom-keys');
  const newChild = tools.querySelector('[data-bom-new-child]');
  const results = tools.querySelector('[role=listbox]');
  const status = tools.querySelector('[data-bom-status]');
  const more = tools.querySelector('[data-bom-more]');
  const creator = page.querySelector('[data-bom-create-child]');
  const field = name => creator.elements.namedItem(name);
  const selected = new Set();
  let matches = [];
  let cursor = 0;
  let limit = PAGE_SIZE;

  function highlight(index, scroll = false) {
    const previous = results.children[cursor];
    previous?.setAttribute('aria-selected', 'false');
    cursor = index;
    const active = results.children[index];
    if (!active) {
      search.removeAttribute('aria-activedescendant');
      return;
    }
    active.setAttribute('aria-selected', 'true');
    search.setAttribute('aria-activedescendant', active.id);
    if (scroll) active.scrollIntoView({block: 'nearest'});
  }

  function renderOptions(start = 0) {
    const fragment = document.createDocumentFragment();
    for (let i = start; i < Math.min(matches.length, limit); i++) {
      const part = matches[i];
      const option = document.createElement('div');
      option.role = 'option';
      option.id = 'bom-match-' + i;
      option.dataset.index = String(i);
      option.setAttribute('aria-selected', 'false');
      for (const text of [part.code, part.name, part.kind, part.spec || '—', '加入 ＋']) {
        const cell = document.createElement('span');
        cell.textContent = text;
        option.append(cell);
      }
      fragment.append(option);
    }
    results.append(fragment);
    results.hidden = !matches.length;
    more.hidden = matches.length <= limit;
    search.setAttribute('aria-expanded', String(matches.length > 0));
  }

  function filter() {
    const term = key(search.value);
    const excluded = new Set(selected);
    if (master.value.trim()) excluded.add(key(master.value));
    matches = findBomParts(catalog, search.value, excluded);
    results.replaceChildren();
    results.scrollTop = 0;
    limit = PAGE_SIZE;
    renderOptions();
    highlight(0);
    let message = '';
    if (term && selected.has(term)) message = '该子件已在清单中，请直接修改用量。';
    else if (term && term === key(master.value)) message = '母件不能作为自己的子件。';
    else if (term && !matches.length) message = '没有匹配的子件，可选择「新建子件」。';
    status.textContent = message;
    if (term && document.activeElement === search) {
      search.closest('tr').scrollIntoView({block: 'nearest'});
    }
  }

  function total() {
    const quantities = Array.from(rows.querySelectorAll('[name=child_qty]'), input => input.valueAsNumber);
    const sum = quantities.reduce((a, b) => a + b, 0);
    form.querySelector('[data-bom-total]').textContent = quantities.some(qty => !(qty > 0)) ? '—' : Number(sum.toFixed(6));
  }

  function activate(input) {
    search.setAttribute('aria-expanded', 'false');
    search.removeAttribute('aria-activedescendant');
    search = input;
    const entry = search.closest('.bom-entry');
    entry.append(keys, newChild);
    entry.after(suggestions);
    filter();
  }

  function refresh(preferred) {
    if (!rows.querySelector('[data-bom-entry-row]')) rows.append(emptyRow.cloneNode(true));
    selected.clear();
    Array.from(rows.rows).forEach((row, index) => {
      const code = row.querySelector('[name=child_code]')?.value;
      numberRow(row, index + 1, code);
      if (!code) {
        row.querySelector('[data-bom-find-child]').setAttribute('aria-label', `第 ${index + 1} 行搜索已有子件`);
        return;
      }
      selected.add(key(code));
      const part = catalog.get(key(code));
      if (part?.spec) row.querySelector('[data-bom-cell=spec]').textContent = part.spec;
    });
    form.querySelector('[data-bom-count]').textContent = selected.size + ' 种';
    total();
    activate(preferred || (rows.contains(search) ? search : rows.querySelector('[data-bom-find-child]')));
  }

  function invalid(input, message) {
    input.setCustomValidity(message);
    input.reportValidity();
    input.setCustomValidity('');
  }

  function add(part) {
    if (!part) return;
    if (selected.size >= 500) {
      invalid(creator.hidden ? search : field('code'), '子件清单最多 500 行。');
      return;
    }
    const row = template.content.querySelector('tr').cloneNode(true);
    const set = (name, value) => { row.querySelector('[name="' + name + '"]').value = value; };
    set('child_code', part.code);
    set('child_qty', part.qty || 1);
    row.querySelector('[name=child_qty]').setAttribute('aria-label', part.code + ' 装配用量');
    row.querySelector('[data-bom-remove-row]').setAttribute('aria-label', '移除 ' + part.code);
    for (const cell of row.querySelectorAll('[data-bom-cell]')) {
      cell.textContent = part[cell.dataset.bomCell] || '—';
    }
    if (part.fresh || part.reference) {
      set('new_name', part.name);
      set('new_kind', part.kind);
      if (part.kind === '冲压件') {
        set('new_spec', part.spec);
        set('new_pieces', part.pieces);
        set('new_net_weight', part.weight);
      }
      row.querySelector('[data-bom-fresh]').hidden = !part.fresh;
    }
    if (!creator.hidden) closeCreator();
    search.closest('tr').replaceWith(row);
    if (!row.nextElementSibling) rows.append(emptyRow.cloneNode(true));
    const nextSearch = row.nextElementSibling.querySelector('[data-bom-find-child]');
    refresh(nextSearch);
    if (nextSearch) nextSearch.focus();
    else row.querySelector('[name=child_qty]').select();
  }

  rows.addEventListener('focusin', event => {
    if (event.target.matches('[data-bom-find-child]') && event.target !== search) activate(event.target);
  });
  master.addEventListener('input', filter);
  rows.addEventListener('keydown', event => {
    if (event.target !== search || event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      if (event.repeat) return;
      if (matches.length) add(matches[cursor]);
      else if (search.value.trim() && !selected.has(key(search.value)) && key(search.value) !== key(master.value)) openCreator();
    }
    if (!matches.length || !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
    event.preventDefault();
    const next = Math.max(0, Math.min(matches.length - 1, cursor + (event.key === 'ArrowUp' ? -1 : 1)));
    if (next >= limit) showMore();
    highlight(next, true);
  });
  function showMore() {
    limit += PAGE_SIZE;
    renderOptions(limit - PAGE_SIZE);
  }
  more.addEventListener('click', showMore);
  results.addEventListener('click', event => {
    const option = event.target.closest('[role=option]');
    if (option) add(matches[Number(option.dataset.index)]);
  });
  rows.addEventListener('input', event => {
    if (event.target === search) filter();
    else total();
  });
  rows.addEventListener('click', event => {
    const button = event.target.closest('[data-bom-insert-row], [data-bom-remove-row]');
    if (!button) return;
    const row = button.closest('tr');
    if (button.hasAttribute('data-bom-insert-row')) {
      const added = emptyRow.cloneNode(true);
      row.after(added);
      refresh(added.querySelector('[data-bom-find-child]'));
      search.focus();
    } else {
      const next = row.nextElementSibling;
      row.remove();
      refresh(next?.querySelector('[data-bom-find-child]'));
      (next?.querySelector('[name=child_qty]') || search).focus();
    }
  });

  function showStampFields() {
    const stamp = field('kind').value === '冲压件';
    for (const label of creator.querySelectorAll('[data-bom-new-stamp]')) {
      label.hidden = !stamp;
      label.querySelector('input').disabled = !stamp;
    }
  }

  function openCreator() {
    rows.inert = true;
    creator.hidden = false;
    field('code').value = matches.length ? '' : search.value.trim();
    showStampFields();
    field(field('code').value ? 'name' : 'code').focus();
  }

  function closeCreator() {
    creator.reset();
    creator.querySelector('[data-bom-pending]').textContent = '';
    creator.hidden = true;
    rows.inert = false;
    search.focus();
    search.select();
  }

  newChild.addEventListener('click', openCreator);
  creator.querySelector('[data-bom-close-child]').addEventListener('click', closeCreator);
  field('kind').addEventListener('change', showStampFields);
  creator.addEventListener('submit', event => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(creator));
    for (const name of ['code', 'name', 'spec']) {
      if (name in data && !data[name].trim()) return invalid(field(name), '请填写有效内容。');
    }
    const code = key(data.code);
    if (code === key(master.value)) return invalid(field('code'), '母件不能作为自己的子件。');
    if (selected.has(code) || catalog.has(code)) return invalid(field('code'), '编码已存在，请搜索已有子件或修改清单用量。');
    if (data.spec) {
      const dims = specKey(data.spec).split('×');
      if (dims.length !== 3 || dims.some(d => !(Number(d) > 0))) {
        return invalid(field('spec'), '请按厚 × 宽 × 长填写三个正数。');
      }
    }
    add({...data, code: data.code.trim(), name: data.name.trim(), fresh: true});
  });

  // Keep keyboard saves on the same submitter as clicks, including the shared confirmation dialog.
  function navigate(event) {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.key !== 'Enter' || !event.target.matches('input')) return;
    event.preventDefault();
    const targetForm = event.currentTarget;
    if (event.ctrlKey || event.metaKey) {
      targetForm.requestSubmit(targetForm.querySelector('button[type=submit]'));
      return;
    }
    const inputs = Array.from(targetForm.querySelectorAll('input[name]:not([type=hidden]):enabled'));
    const next = inputs[inputs.indexOf(event.target) + 1];
    if (next) {
      next.focus();
      next.select();
    } else if (targetForm === creator) creator.requestSubmit();
    else if (creator.hidden) search.focus();
    else field('code').focus();
  }
  form.addEventListener('keydown', navigate);
  creator.addEventListener('keydown', navigate);
  form.addEventListener('submit', event => {
    const code = key(master.value);
    const name = form.elements.namedItem('name');
    let problem;
    if (!creator.hidden) {
      event.preventDefault();
      event.stopPropagation();
      creator.querySelector('[data-bom-pending]').textContent = '请先加入清单或取消新建子件。';
      field('code').focus();
      return;
    }
    if (!code || selected.has(code)) problem = [master, '请填写与子件不同的母件编码。'];
    else if (!master.readOnly && catalog.has(code)) problem = [master, '编码已存在，请从生产 BOM 打开已有母件编辑。'];
    else if (!name.value.trim()) problem = [name, '请填写母件名称。'];
    if (problem) {
      event.preventDefault();
      event.stopPropagation();
      invalid(...problem);
    }
  });
  document.addEventListener('submit', event => {
    if (event.target !== form || event.defaultPrevented) return;
    if (save.disabled) {
      event.preventDefault();
      return;
    }
    save.disabled = true;
    save.textContent = '正在保存…';
  });
  refresh();
  save.disabled = false;
  guardAssemblyExit(page, form, creator, save);
}
