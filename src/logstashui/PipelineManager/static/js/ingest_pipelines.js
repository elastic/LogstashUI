/*
 * Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
 * or more contributor license agreements. Licensed under the Elastic License;
 * you may not use this file except in compliance with the Elastic License.
 */

// Elastic Ingest Pipelines tab: card and list views, search, filters, and per-pipeline actions.
// Everything is scoped by connection id because several rows can be expanded.

const INGEST_VIEW_KEY = 'logstashui.ingestPipelines.view';
const ingestLists = {};

function ingestFilterState(esId) {
  const needle = document.getElementById(`ingestSearch-${esId}`).value.trim().toLowerCase();
  const showManaged = document.getElementById(`ingestShowManaged-${esId}`).checked;
  const showDeprecated = document.getElementById(`ingestShowDeprecated-${esId}`).checked;
  const allowed = kind => (showManaged || !kind.includes('managed'))
    && (showDeprecated || !kind.includes('deprecated'));
  return { needle, allowed };
}

/**
 * Set up a freshly loaded tab: restore the saved view and apply the filters.
 *
 * @param {string} esId Connection pk.
 */
window.ingestInit = function (esId) {
  delete ingestLists[esId];
  ingestSetView(esId, localStorage.getItem(INGEST_VIEW_KEY) === 'list' ? 'list' : 'card', false);
  ingestFilter(esId);
};

/**
 * Apply the search box and the Managed/Deprecated toggles to both views.
 *
 * Filtered-out pipelines are hidden in every call tree, a card is hidden when
 * none of its entry pipelines are left, and the list goes back to page 1.
 *
 * @param {string} esId Connection pk.
 */
window.ingestFilter = function (esId) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  if (!grid) return;
  const { needle, allowed } = ingestFilterState(esId);

  document.querySelectorAll(`.ingest-detail-${esId} [data-kind]`).forEach(el => {
    el.classList.toggle('hidden', !allowed(el.dataset.kind));
  });

  let shown = 0;
  grid.querySelectorAll('.ingest-card').forEach(card => {
    const match = card.dataset.kinds.split(' ').some(allowed)
      && (!needle || card.dataset.search.includes(needle));
    card.classList.toggle('hidden', !match);
    if (match) shown++;
    else if (card.getAttribute('aria-expanded') === 'true') setExpanded(card, false);
  });
  document.getElementById(`ingestNoResults-${esId}`).classList.toggle('hidden', shown > 0);

  const list = ingestLists[esId];
  if (list) {
    list.page = 1;
    renderIngestList(esId);
  }
};

/**
 * Expand a card's call tree below its row, or collapse it if already open.
 * Opening a card collapses any other open card in the same connection.
 *
 * @param {string} esId Connection pk.
 * @param {number} index 1-based card position.
 */
window.ingestToggle = function (esId, index) {
  const card = document.getElementById(`ingestCard-${esId}-${index}`);
  const opening = card.getAttribute('aria-expanded') !== 'true';
  document.querySelectorAll(`#ingestGrid-${esId} .ingest-card[aria-expanded="true"]`)
    .forEach(open => setExpanded(open, false));
  if (opening) setExpanded(card, true);
};

function setExpanded(card, expanded) {
  card.setAttribute('aria-expanded', String(expanded));
  const panel = document.getElementById(card.id.replace('ingestCard-', 'ingestDetail-'));
  panel.classList.toggle('hidden', !expanded);
  if (!expanded) return;
  if (!panel.dataset.loaded) {
    panel.dataset.loaded = '1';
    htmx.ajax('GET', panel.dataset.url, { target: panel, swap: 'innerHTML' });
  }
  // Square the panel's top corner where the card meets the grid edge, so the two read as one shape.
  const cardBox = card.getBoundingClientRect();
  const gridBox = card.parentElement.getBoundingClientRect();
  const edges = [];
  if (cardBox.left - gridBox.left < 1) edges.push('left');
  if (gridBox.right - cardBox.right < 1) edges.push('right');
  panel.dataset.edge = edges.join(' ');
}

document.addEventListener('htmx:afterSwap', event => {
  const panel = event.target.closest && event.target.closest('[id^="ingestDetail-"]');
  if (panel) ingestFilter(panel.closest('[data-ingest-es]').dataset.ingestEs);
});

/**
 * Show or hide the pipelines a tree row calls.
 *
 * @param {HTMLButtonElement} button The row's chevron.
 */
window.ingestToggleChildren = function (button) {
  const open = button.getAttribute('aria-expanded') !== 'true';
  button.setAttribute('aria-expanded', String(open));
  button.querySelector('svg').classList.toggle('-rotate-90', !open);
  button.closest('.ingest-node').querySelector(':scope > .ingest-children').classList.toggle('hidden', !open);
};

/**
 * Switch between card and list view and remember the choice.
 *
 * The list loads on first use. If an action changed pipelines while in list
 * view, going back to cards reloads the tab so the cards match.
 *
 * @param {string} esId Connection pk.
 * @param {'card'|'list'} view View to show.
 * @param {boolean} [remember=true] Save the choice in localStorage.
 */
window.ingestSetView = function (esId, view, remember = true) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  if (!grid) return;
  if (remember) localStorage.setItem(INGEST_VIEW_KEY, view);
  if (view === 'card' && grid.dataset.stale) {
    htmx.ajax('GET', grid.dataset.paneUrl, { target: `#ingestPane-${esId}`, swap: 'innerHTML' });
    return;
  }
  document.getElementById(`ingestCards-${esId}`).classList.toggle('hidden', view !== 'card');
  document.getElementById(`ingestList-${esId}`).classList.toggle('hidden', view !== 'list');
  document.getElementById(`ingestViewCard-${esId}`).classList.toggle('btn-primary', view === 'card');
  document.getElementById(`ingestViewList-${esId}`).classList.toggle('btn-primary', view === 'list');
  if (view === 'list' && !grid.dataset.listLoaded) loadIngestList(esId);
};

function loadIngestList(esId) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  grid.dataset.listLoaded = '1';
  htmx.ajax('GET', grid.dataset.listUrl, { target: `#ingestList-${esId}`, swap: 'innerHTML' });
}

/**
 * Read the rows the list partial shipped and draw the first page.
 * Keeps the sort and page size across reloads after an action.
 *
 * @param {string} esId Connection pk.
 */
window.ingestInitList = function (esId) {
  const previous = ingestLists[esId] || {};
  ingestLists[esId] = {
    rows: JSON.parse(document.getElementById(`ingestRows-${esId}`).textContent),
    sortKey: previous.sortKey || 'name',
    sortDir: previous.sortDir || 1,
    pageSize: previous.pageSize || 10,
    page: Math.max(previous.page || 1, 1),
  };
  document.getElementById(`ingestListPageSize-${esId}`).value = String(ingestLists[esId].pageSize);
  renderIngestList(esId);
};

/**
 * Sort the list by a column; clicking the same column again reverses it.
 *
 * @param {string} esId Connection pk.
 * @param {'name'|'description'|'processor_count'} key Row field.
 */
window.ingestSort = function (esId, key) {
  const list = ingestLists[esId];
  list.sortDir = list.sortKey === key ? -list.sortDir : 1;
  list.sortKey = key;
  list.page = 1;
  renderIngestList(esId);
};

window.ingestSetPageSize = function (esId, size) {
  const list = ingestLists[esId];
  list.pageSize = Number(size);
  list.page = 1;
  renderIngestList(esId);
};

window.ingestGoToPage = function (esId, page, relative = false) {
  const list = ingestLists[esId];
  list.page = Math.max(1, relative ? list.page + page : page);
  renderIngestList(esId);
};

function visibleIngestRows(esId) {
  const list = ingestLists[esId];
  const { needle, allowed } = ingestFilterState(esId);
  const { sortKey, sortDir } = list;
  return list.rows
    .filter(row => allowed(row.kind) && (!needle || row.search_text.includes(needle)))
    .sort((a, b) => {
      const order = sortKey === 'processor_count'
        ? a[sortKey] - b[sortKey]
        : String(a[sortKey] || '').localeCompare(String(b[sortKey] || ''));
      return sortDir * (order || a.name.localeCompare(b.name));
    });
}

function renderIngestList(esId) {
  const body = document.getElementById(`ingestListBody-${esId}`);
  const list = ingestLists[esId];
  if (!body || !list) return;
  const rows = visibleIngestRows(esId);
  const pageCount = Math.max(1, Math.ceil(rows.length / list.pageSize));
  list.page = Math.min(list.page, pageCount);
  const start = (list.page - 1) * list.pageSize;
  const pageRows = rows.slice(start, start + list.pageSize);
  const editorUrl = document.getElementById(`ingestListTable-${esId}`).dataset.editorUrl;

  body.innerHTML = pageRows.map(row => ingestRowHtml(esId, row, editorUrl)).join('');
  document.getElementById(`ingestListEmpty-${esId}`).classList.toggle('hidden', rows.length > 0);
  document.getElementById(`ingestListRange-${esId}`).textContent =
    `Showing ${rows.length ? start + 1 : 0} to ${start + pageRows.length} of ${rows.length} pipelines`;
  document.getElementById(`ingestListPageInfo-${esId}`).textContent = `Page ${list.page} of ${pageCount}`;
  document.getElementById(`ingestListPrev-${esId}`).disabled = list.page <= 1;
  document.getElementById(`ingestListNext-${esId}`).disabled = list.page >= pageCount;
  document.querySelectorAll(`#ingestListTable-${esId} [data-sort]`).forEach(el => {
    el.textContent = el.dataset.sort === list.sortKey ? (list.sortDir > 0 ? '↑' : '↓') : '';
  });
}

function ingestRowHtml(esId, row, editorUrl) {
  const icon = row.icon
    ? `<span class="w-10 h-10 p-1 rounded bg-white/90 flex items-center justify-center"><img src="${escapeHtml(row.icon)}" alt="" loading="lazy" class="max-w-full max-h-full"></span>`
    : `<span class="w-10 h-10 rounded bg-gray-700 flex items-center justify-center font-bold text-gray-400">${escapeHtml((row.label || row.name).charAt(0).toUpperCase())}</span>`;
  const badges = (row.managed ? '<span class="px-1.5 rounded text-[11px] font-medium border border-gray-500 text-gray-300">Managed</span>' : '')
    + (row.deprecated ? '<span class="px-1.5 rounded text-[11px] bg-amber-500/15 text-amber-300 border border-amber-500/30">Deprecated</span>' : '');
  const href = `${editorUrl}&pipeline=${encodeURIComponent(row.name)}`;
  return `<tr class="border-b border-gray-700/60 hover:bg-gray-700/30">
    <td>${icon}</td>
    <td><div class="flex flex-wrap items-center gap-x-2 gap-y-1"><a href="${escapeHtml(href)}" class="text-blue-400 hover:underline [overflow-wrap:anywhere]">${escapeHtml(row.name)}</a>${badges}</div></td>
    <td class="text-gray-300">${escapeHtml(row.description || '')}</td>
    <td class="text-right text-gray-300">${row.processor_count}</td>
    <td class="text-right"><button type="button" class="btn btn-ghost btn-sm btn-square" aria-label="Actions"
        data-name="${escapeHtml(row.name)}" data-callers="${escapeHtml(JSON.stringify(row.called_by))}"
        onclick="ingestOpenMenu(event, '${esId}')">
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" fill="currentColor" class="w-5 h-5"><path d="M10 3a1.5 1.5 0 1 1 0 3 1.5 1.5 0 0 1 0-3ZM10 8.5a1.5 1.5 0 1 1 0 3 1.5 1.5 0 0 1 0-3ZM11.5 15.5a1.5 1.5 0 1 0-3 0 1.5 1.5 0 0 0 3 0Z" /></svg>
    </button></td>
  </tr>`;
}

function closeIngestMenu() {
  document.getElementById('ingestActionMenu')?.remove();
}

document.addEventListener('click', closeIngestMenu);
document.addEventListener('scroll', closeIngestMenu, true);

/**
 * Open the actions menu (Edit, Duplicate, Rename, Delete) at the clicked button.
 * Used by list rows and expanded-card rows alike.
 *
 * @param {MouseEvent} event Click on a three-dot button carrying
 *   ``data-name`` and ``data-callers`` (JSON list of calling pipelines).
 * @param {string} esId Connection pk.
 */
window.ingestOpenMenu = function (event, esId) {
  event.stopPropagation();
  closeIngestMenu();
  const button = event.currentTarget;
  const name = button.dataset.name;
  const row = { name, called_by: JSON.parse(button.dataset.callers || '[]') };
  const editorUrl = button.closest('[data-editor-url]').dataset.editorUrl;
  const menu = document.createElement('div');
  menu.id = 'ingestActionMenu';
  menu.className = 'fixed z-50 w-44 py-1 bg-gray-800 border border-gray-700 rounded-md shadow-lg text-sm';
  const items = [
    ['Edit', 'text-gray-200', () => { window.location.href = `${editorUrl}&pipeline=${encodeURIComponent(name)}`; }],
    ['Duplicate', 'text-gray-200', () => ingestPost(esId, 'duplicate', { pipeline: name })],
    ['Rename', 'text-gray-200', () => openIngestModal(esId, 'Rename', row)],
    ['Delete', 'text-red-400', () => openIngestModal(esId, 'Delete', row)],
  ];
  items.forEach(([label, color, handler]) => {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = `block w-full px-4 py-2 text-left hover:bg-gray-700 ${color}`;
    item.textContent = label;
    item.addEventListener('click', () => { closeIngestMenu(); handler(); });
    menu.appendChild(item);
  });
  document.body.appendChild(menu);
  const box = button.getBoundingClientRect();
  const below = box.bottom + menu.offsetHeight < window.innerHeight;
  menu.style.top = `${below ? box.bottom + 4 : box.top - menu.offsetHeight - 4}px`;
  menu.style.left = `${box.right - menu.offsetWidth}px`;
};

function openIngestModal(esId, kind, row) {
  const modal = document.getElementById(`ingest${kind}Modal-${esId}`);
  modal.dataset.pipeline = row.name;
  modal.querySelector('[data-field="name"]').textContent = row.name;
  const warning = modal.querySelector('[data-field="warning"]');
  const callers = row.called_by || [];
  warning.classList.toggle('hidden', !callers.length);
  if (callers.length) {
    const shown = callers.slice(0, 3).join(', ') + (callers.length > 3 ? ` and ${callers.length - 3} more` : '');
    warning.textContent = `Called within ${callers.length} pipeline${callers.length > 1 ? 's' : ''} (${shown}). `
      + `They won't be updated and will fail to find it.`;
  }
  const input = modal.querySelector('[data-field="input"]');
  if (input) input.value = row.name;
  modal.showModal();
  if (input) input.select();
}

window.ingestSubmitRename = function (esId) {
  const modal = document.getElementById(`ingestRenameModal-${esId}`);
  const newName = modal.querySelector('[data-field="input"]').value.trim();
  if (!newName || newName === modal.dataset.pipeline) return;
  modal.close();
  ingestPost(esId, 'rename', { pipeline: modal.dataset.pipeline, new_name: newName });
};

window.ingestSubmitDelete = function (esId) {
  const modal = document.getElementById(`ingestDeleteModal-${esId}`);
  modal.close();
  ingestPost(esId, 'delete', { pipeline: modal.dataset.pipeline });
};

function ingestCsrfToken() {
  return document.querySelector('[name=csrfmiddlewaretoken]')?.value
    || document.cookie.split('; ').find(c => c.startsWith('csrftoken='))?.split('=')[1]
    || '';
}

/**
 * POST a pipeline action, toast the result, and reload the list on success.
 *
 * @param {string} esId Connection pk.
 * @param {'duplicate'|'rename'|'delete'} action Action name.
 * @param {Object<string, string>} data Form fields.
 */
async function ingestPost(esId, action, data) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  let result;
  try {
    const response = await fetch(grid.dataset[`${action}Url`], {
      method: 'POST',
      headers: { 'X-CSRFToken': ingestCsrfToken() },
      body: new URLSearchParams(data),
    });
    const text = await response.text();
    try {
      result = JSON.parse(text);
    } catch {
      result = { success: false, error: text || `Request failed (${response.status})` };
    }
  } catch (error) {
    result = { success: false, error: error.message };
  }
  showToast(result.success ? result.message : result.error, result.success ? 'success' : 'error');
  if (!result.success && action !== 'rename') return;
  if (document.getElementById(`ingestCards-${esId}`).classList.contains('hidden')) {
    grid.dataset.stale = '1';
    loadIngestList(esId);
  } else {
    reloadIngestCards(esId);
  }
}

// Reload the tab after a change, keeping the search, filters, and open card.
function reloadIngestCards(esId) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  const field = id => document.getElementById(`${id}-${esId}`);
  const saved = {
    search: field('ingestSearch').value,
    managed: field('ingestShowManaged').checked,
    deprecated: field('ingestShowDeprecated').checked,
    open: grid.querySelector('.ingest-card[aria-expanded="true"] [title]')?.title,
  };
  htmx.ajax('GET', grid.dataset.paneUrl, { target: `#ingestPane-${esId}`, swap: 'innerHTML' }).then(() => {
    if (!field('ingestSearch')) return;
    field('ingestSearch').value = saved.search;
    field('ingestShowManaged').checked = saved.managed;
    field('ingestShowDeprecated').checked = saved.deprecated;
    ingestFilter(esId);
    const card = [...document.querySelectorAll(`#ingestGrid-${esId} .ingest-card`)]
      .find(c => c.querySelector('[title]')?.title === saved.open);
    if (card) setExpanded(card, true);
  });
}
