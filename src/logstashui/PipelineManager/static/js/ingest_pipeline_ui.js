/*
 * Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
 * or more contributor license agreements. Licensed under the Elastic License;
 * you may not use this file except in compliance with the Elastic License.
 */

// Ingest pipeline editor: UI mode. Shows the pipeline definition as processor cards, like the
// Logstash UI mode, with forms generated from the processor catalog (ingest_processors.py).
// Processors are addressed by paths into the definition, e.g. ['processors', 2, 'set', 'on_failure', 0].

const INGEST_SYSTEM_FIELDS = ['created_date', 'created_date_millis', 'modified_date', 'modified_date_millis'];
const INGEST_COMMON_KEYS = new Set(['description', 'if', 'ignore_failure', 'tag', 'on_failure']);
const INGEST_STATUS_STYLES = {
  success: ['Success', 'bg-green-500/15 text-green-300 border-green-500/40'],
  error: ['Error', 'bg-red-500/15 text-red-300 border-red-500/40'],
  error_ignored: ['Error ignored', 'bg-amber-500/15 text-amber-300 border-amber-500/40'],
  error_handled: ['Error handled', 'bg-amber-500/15 text-amber-300 border-amber-500/40'],
  skipped: ['Skipped', 'bg-gray-500/15 text-gray-300 border-gray-500/40'],
  dropped: ['Dropped', 'bg-amber-500/15 text-amber-300 border-amber-500/40'],
};

const INGEST_PLUS_ICON = '<svg class="w-3 h-3 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 6v6m0 0v6m0-6h6m-6 0H6"/></svg>';

const IngestState = {
  pipeline: {},
  mode: 'ui',
  baseline: '',
  catalog: { categories: [], common: [], processors: {} },
  esId: '',
  name: '',
  imagesUrl: '/static/images/',
};

/** The processor's image, reusing the Logstash plugin images (see "icon" in the overlay). */
function ingestIcon(def, size = 'w-5 h-5') {
  return `<img src="${IngestState.imagesUrl}${encodeURIComponent(def?.icon || 'mutate')}.png" alt="" class="${size} object-contain shrink-0" onerror="this.style.display='none';">`;
}

function ingestById(id) {
  return document.getElementById(id);
}

function ingestType(proc) {
  return proc && typeof proc === 'object' ? Object.keys(proc)[0] : undefined;
}

function ingestConfigOf(proc) {
  const type = ingestType(proc);
  const config = type ? proc[type] : null;
  return config && typeof config === 'object' ? config : {};
}

function ingestGet(path) {
  return path.reduce((node, key) => (node == null ? undefined : node[key]), IngestState.pipeline);
}

/**
 * Resolve the array a list path points at.
 *
 * @param {Array} path List path, e.g. ['processors'] or ['processors', 0, 'set', 'on_failure'].
 * @param {boolean} create Create the array (and missing parents) when it doesn't exist.
 * @returns {Array|null} The live array, or null.
 */
function ingestList(path, create = false) {
  let node = IngestState.pipeline;
  for (const key of path.slice(0, -1)) {
    if (node[key] == null) {
      if (!create) return null;
      node[key] = {};
    }
    node = node[key];
  }
  const last = path[path.length - 1];
  if (!Array.isArray(node[last])) {
    if (!create) return null;
    node[last] = [];
  }
  return node[last];
}

function ingestPathKey(path) {
  return JSON.stringify(path);
}

function ingestHumanize(name) {
  const text = name.replace(/_/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function ingestFormat(value, max = 60) {
  let text;
  if (typeof value === 'string') text = value;
  else if (Array.isArray(value) && value.every(item => typeof item !== 'object')) text = value.join(', ');
  else text = JSON.stringify(value);
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

function ingestDocHtml(text) {
  return escapeHtml(text || '').replace(/\n/g, ' ').replace(/`([^`]+)`/g, '<code class="text-gray-300">$1</code>');
}

/** Pipeline definition without empty on_failure lists and system timestamps; what Save sends. */
function ingestClean(pipeline) {
  const copy = JSON.parse(JSON.stringify(pipeline));
  INGEST_SYSTEM_FIELDS.forEach(key => delete copy[key]);
  const prune = list => (list || []).forEach(proc => {
    const config = ingestConfigOf(proc);
    if (Array.isArray(config.on_failure)) {
      prune(config.on_failure);
      if (!config.on_failure.length) delete config.on_failure;
    }
    if (ingestType(proc) === 'foreach' && config.processor) prune([config.processor]);
  });
  prune(copy.processors);
  prune(copy.on_failure);
  if (Array.isArray(copy.on_failure) && !copy.on_failure.length) delete copy.on_failure;
  return copy;
}

/**
 * Fill a processor's summary template from its config.
 *
 * The first template whose placeholders are all set wins.
 *
 * @param {Object|undefined} def Catalog entry.
 * @param {Object} config Processor config.
 * @returns {string} Summary text, or '' when no template fits.
 *
 * @example
 *   ingestSummary({summary: ['Sets "{field}" to {value}']}, {field: 'a', value: 1})  // 'Sets "a" to 1'
 */
function ingestSummary(def, config) {
  for (const template of def?.summary || []) {
    const names = [...template.matchAll(/\{(\w+)\}/g)].map(match => match[1]);
    if (names.every(name => config[name] !== undefined && config[name] !== '')) {
      return template.replace(/\{(\w+)\}/g, (_, name) => ingestFormat(config[name], 50));
    }
  }
  return '';
}

/**
 * Format a setting for a card chip the way the Logstash editor does (formatConfigValue).
 *
 * @example
 *   ingestChipValue(['a', 'b'])          // '"a", "b"'
 *   ingestChipValue({k: 'v', n: {}})     // '"k" => "v", "n" => {...}'
 *   ingestChipValue([{a: 1}, {b: 2}])    // '[2 entries]'
 */
function ingestChipValue(value) {
  const clean = item => (typeof item === 'string' ? item.replace(/^"|"$/g, '') : String(item));
  const clip = (text, max) => (text.length > max ? `${text.substring(0, max)}...` : text);
  if (Array.isArray(value)) {
    if (!value.length) return '[]';
    if (value[0] !== null && typeof value[0] === 'object' && !Array.isArray(value[0])) {
      return `[${value.length} ${value.length === 1 ? 'entry' : 'entries'}]`;
    }
    return clip(value.map(item => `"${clean(item)}"`).join(', '), 50);
  }
  if (value !== null && typeof value === 'object') {
    const entries = Object.entries(value);
    if (!entries.length) return '{}';
    return clip(entries.map(([key, item]) => (item !== null && typeof item === 'object'
      ? `"${clean(key)}" => {...}` : `"${clean(key)}" => "${clean(item)}"`)).join(', '), 50);
  }
  return clip(clean(value), 30);
}

/** Pill colors per category, in the Logstash editor's plugin-type palette. */
function ingestCategoryColor(category) {
  return {
    Fields: 'bg-blue-900/50 text-blue-300',
    Parse: 'bg-purple-900/50 text-purple-300',
    Transform: 'bg-green-900/50 text-green-300',
    Enrich: 'bg-yellow-900/50 text-yellow-300',
    'Flow control': 'bg-cyan-900/50 text-cyan-300',
  }[category] || 'bg-gray-700 text-gray-300';
}

/** Path of a processor object in the pipeline, found by identity; null when it's gone. */
function ingestFindPath(target) {
  let found = null;
  const visit = (proc, path) => {
    if (found) return;
    if (proc === target) {
      found = path;
      return;
    }
    const type = ingestType(proc);
    const config = ingestConfigOf(proc);
    (Array.isArray(config.on_failure) ? config.on_failure : []).forEach((child, index) => visit(child, [...path, type, 'on_failure', index]));
    if (type === 'foreach' && config.processor) visit(config.processor, [...path, 'foreach', 'processor']);
  };
  ['processors', 'on_failure'].forEach(key => (IngestState.pipeline[key] || []).forEach((proc, index) => visit(proc, [key, index])));
  return found;
}

/** A processor's ``if`` as a string, or null when it has none. */
function ingestCondition(proc) {
  const condition = ingestConfigOf(proc).if;
  return typeof condition === 'string' && condition.trim() ? condition : null;
}

/**
 * Split a processor list into runs that share a condition.
 *
 * Example:
 *   ingestConditionGroups([{set: {}}, {set: {if: 'a'}}, {set: {if: 'a'}}])
 *   // [{start: 0, end: 1, condition: null}, {start: 1, end: 3, condition: 'a'}]
 */
function ingestConditionGroups(list) {
  const groups = [];
  list.forEach((proc, index) => {
    const condition = ingestCondition(proc);
    const last = groups[groups.length - 1];
    if (condition !== null && last?.condition === condition) last.end = index + 1;
    else groups.push({ start: index, end: index + 1, condition });
  });
  return groups;
}

/** Give a processor a condition, or take it away when ``condition`` is empty. */
function ingestSetCondition(proc, condition) {
  const config = ingestConfigOf(proc);
  if (condition) config.if = condition;
  else delete config.if;
}

// ---------------------------------------------------------------------------
// Rendering

const IngestUI = {
  render() {
    const processors = ingestById('processorsList');
    if (!processors) return;
    if (IngestMove.path) IngestMove.cancel();
    processors.innerHTML = this.renderList(['processors'], 'Add Processor');
    ingestById('failureList').innerHTML = this.renderList(['on_failure'], 'Add Failure Processor');
    const count = list => (list ? `(${list.length})` : '(0)');
    ingestById('processorsCount').textContent = count(IngestState.pipeline.processors);
    ingestById('failureCount').textContent = count(IngestState.pipeline.on_failure);
    IngestTest.applyStatuses();
  },

  /**
   * Render a processor list. Consecutive processors with the same ``if`` share a condition
   * block, like a Logstash ``if``; the gaps inside it give a processor that condition and
   * the gaps outside take it away.
   */
  renderList(listPath, addLabel, depth = 0) {
    const list = ingestList(listPath) || [];
    let html = '';
    ingestConditionGroups(list).forEach(group => {
      html += this.insertionPoint(listPath, group.start, false, addLabel, '');
      html += group.condition === null
        ? this.card([...listPath, group.start], list[group.start], true, depth)
        : this.conditionBlock(listPath, group, addLabel, depth);
    });
    if (!list.length && listPath.length === 1) {
      html += `<p class="text-sm text-gray-500 text-center py-4">${listPath[0] === 'processors'
        ? 'No processors yet. Documents pass through unchanged.'
        : 'No failure processors. A failing processor stops the pipeline and the document is rejected.'}</p>`;
    }
    return html + this.insertionPoint(listPath, list.length, true, addLabel, '');
  },

  insertionPoint(listPath, index, last, label, condition) {
    return `<div class="insertion-point${last ? ' always-visible' : ''}" data-list="${escapeHtml(ingestPathKey(listPath))}" data-index="${index}" data-condition="${escapeHtml(condition)}">
      <div class="insertion-buttons"><button type="button" class="insertion-button add-plugin" data-action="add">${INGEST_PLUS_ICON}${label}</button></div>
    </div>`;
  },

  conditionBlock(listPath, group, addLabel, depth) {
    const list = ingestList(listPath);
    let inner = '';
    for (let index = group.start; index < group.end; index++) {
      inner += this.insertionPoint(listPath, index, false, addLabel, group.condition);
      inner += this.card([...listPath, index], list[index], true, depth + 1);
    }
    inner += this.insertionPoint(listPath, group.end, true, addLabel, group.condition);
    const count = group.end - group.start;
    const iconButton = (action, title, hover, path) => `<button type="button" data-action="${action}" class="text-gray-400 ${hover} opacity-0 group-hover/condition:opacity-100 transition-opacity" title="${title}"><svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="${path}"/></svg></button>`;
    return `<div class="ingest-condition draggable-item ${depth % 2 ? 'bg-gray-600' : 'bg-gray-700'} p-3 rounded mb-2 relative group/condition"
        data-list="${escapeHtml(ingestPathKey(listPath))}" data-start="${group.start}" data-end="${group.end}">
      <button type="button" class="move-handle" data-action="move-condition" title="Click to move this condition">
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 8h16M4 16h16"/></svg>
      </button>
      <div class="border-l-4 border-yellow-500 pl-3">
        <div class="flex justify-between items-start mb-2">
          <div class="flex items-center min-w-0 flex-1">
            <span class="font-medium text-yellow-300 shrink-0">if</span>
            <span class="ml-2 text-xs text-gray-400 font-mono break-all ingest-condition-text">${escapeHtml(group.condition)}</span>
            <button type="button" data-action="edit-condition" class="ml-2 px-2 py-0.5 text-xs font-medium text-blue-400 hover:text-blue-300 hover:bg-blue-900/30 rounded transition-colors flex items-center gap-1 shrink-0">
              <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15.232 5.232l3.536 3.536m-2.036-5.036a2.5 2.5 0 113.536 3.536L6.5 21.036H3v-3.572L16.732 3.732z"/></svg>
              <span>Edit</span>
            </button>
            <span class="ml-2 px-1.5 py-0.5 text-xs rounded-full bg-yellow-900/50 text-yellow-300 shrink-0">${count} processor${count === 1 ? '' : 's'}</span>
          </div>
          <div class="flex space-x-1 ml-2 shrink-0">
            ${iconButton('unwrap-condition', 'Remove the condition and keep its processors', 'hover:text-white', 'M6 18L18 6M6 6l12 12')}
            ${iconButton('delete-condition', 'Remove the condition and its processors', 'hover:text-red-400', 'M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16')}
          </div>
        </div>
        <div class="ml-4 component-container">${inner}</div>
      </div>
    </div>`;
  },

  card(path, proc, inList, depth = 0) {
    const type = ingestType(proc);
    const config = ingestConfigOf(proc);
    const def = IngestState.catalog.processors[type];
    const label = def?.label || type || 'Empty processor';
    const summary = config.description || ingestSummary(def, config);
    const chips = Object.entries(config)
      .filter(([key, value]) => !INGEST_COMMON_KEYS.has(key) && !(type === 'foreach' && key === 'processor') && value !== undefined && value !== null && value !== '')
      .map(([key, value]) => `<span class="text-xs bg-gray-800/50 px-2 py-0.5 rounded max-w-full truncate">${escapeHtml(key)}: ${escapeHtml(ingestChipValue(value))}</span>`);
    if (config.if && !inList) {
      chips.unshift(`<span class="inline-flex items-center gap-1 text-xs bg-amber-500/10 text-amber-200 border border-amber-500/30 px-2 py-0.5 rounded max-w-full font-mono" title="${escapeHtml(config.if)}"><img src="${IngestState.imagesUrl}if.png" alt="if" class="w-3.5 h-3.5 object-contain shrink-0"><span class="truncate">${escapeHtml(ingestFormat(config.if, 50))}</span></span>`);
    }
    if (config.ignore_failure === true) chips.push('<span class="text-xs bg-gray-800/50 text-gray-300 px-2 py-0.5 rounded">ignores failures</span>');
    if (config.tag) chips.push(`<span class="text-xs bg-gray-800/50 text-gray-300 px-2 py-0.5 rounded">tag: ${escapeHtml(ingestFormat(config.tag, 30))}</span>`);

    const menuItems = [
      inList ? '<button type="button" data-action="duplicate" class="w-full text-left px-3 py-1.5 text-sm text-gray-200 hover:bg-gray-700">Duplicate</button>' : '',
      Array.isArray(config.on_failure) ? '' : '<button type="button" data-action="add-failure" class="w-full text-left px-3 py-1.5 text-sm text-gray-200 hover:bg-gray-700">Add on-failure handler</button>',
    ].join('');
    const actions = `
      <button type="button" data-action="edit" class="text-gray-400 hover:text-white opacity-0 group-hover:opacity-100 transition-opacity" title="Configure">
        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 002.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 001.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 00-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 00-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 00-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 00-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 001.066-2.573c-.94-1.543.826-3.31 2.37-2.37.996.608 2.296.07 2.572-1.065z"/><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 12a3 3 0 11-6 0 3 3 0 016 0z"/></svg>
      </button>
      ${menuItems ? `<div class="relative">
        <button type="button" data-action="menu" class="text-gray-400 hover:text-white opacity-0 group-hover:opacity-100 transition-opacity" title="More actions" aria-haspopup="true">
          <svg class="w-4 h-4" fill="currentColor" viewBox="0 0 24 24"><circle cx="5" cy="12" r="1.75"/><circle cx="12" cy="12" r="1.75"/><circle cx="19" cy="12" r="1.75"/></svg>
        </button>
        <div class="ingest-card-menu hidden absolute right-0 top-6 z-20 min-w-48 py-1 bg-gray-800 border border-gray-600 rounded shadow-lg">${menuItems}</div>
      </div>` : ''}
      <button type="button" data-action="delete" class="text-gray-400 hover:text-red-400 opacity-0 group-hover:opacity-100 transition-opacity" title="Remove">
        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"/></svg>
      </button>`;

    let nested = '';
    if (type === 'foreach') {
      const slot = [...path, 'foreach', 'processor'];
      nested += `<div class="ingest-nested bg-gray-800/70 border-purple-500">
        <div class="text-xs font-semibold text-purple-300 mb-1">For each value</div>
        ${config.processor ? this.card(slot, config.processor, false, depth + 1)
          : `<div class="insertion-point always-visible" data-slot="${escapeHtml(ingestPathKey(slot))}"><div class="insertion-buttons"><button type="button" class="insertion-button add-plugin" data-action="add">${INGEST_PLUS_ICON}Add Processor</button></div></div>`}
      </div>`;
    }
    if (Array.isArray(config.on_failure)) {
      nested += `<div class="ingest-nested component-container bg-gray-800/70 border-red-500">
        <div class="text-xs font-semibold text-red-300 mb-1">On failure</div>
        ${this.renderList([...path, type, 'on_failure'], 'Add Failure Processor', depth + 1)}
      </div>`;
    }

    const missing = (def?.fields || [])
      .filter(field => field.required && [undefined, null, ''].includes(config[field.name]))
      .map(field => field.name);
    const warning = missing.length ? `
      <div class="required-fields-badge" title="MISSING REQUIRED FIELDS&#10;${escapeHtml(missing.join(', '))}">!</div>
      <div class="required-fields-warning"><div class="required-fields-warning-title">Missing Required Fields</div><div class="required-fields-warning-list">${escapeHtml(missing.join(', '))}</div></div>` : '';
    const pills = def
      ? `<span class="ml-2 px-1.5 py-0.5 text-xs rounded-full ${ingestCategoryColor(def.category)}">${escapeHtml(def.category)}</span>
         ${def.deprecated ? '<span class="ml-1 px-1.5 py-0.5 text-xs rounded-full bg-red-600/50 text-red-100">Deprecated</span>' : ''}`
      : '<span class="ml-2 px-1.5 py-0.5 text-xs rounded-full bg-amber-900/50 text-amber-300" title="Not in the processor catalog; edited as JSON">Unknown</span>';
    const background = depth % 2 === 0 ? 'bg-gray-700' : 'bg-gray-600';
    return `<div class="ingest-processor draggable-item ${background} p-3 rounded mb-2 relative group" data-path="${escapeHtml(ingestPathKey(path))}">
      <button type="button" class="move-handle" data-action="move" title="Click to move this processor">
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 8h16M4 16h16"/></svg>
      </button>
      <div class="flex justify-between items-start">
        <div class="flex-1 min-w-0">
          <div class="flex items-center flex-wrap gap-y-1">
            ${ingestIcon(def, 'w-5 h-5 mr-2')}
            <span class="font-medium text-white" title="${escapeHtml(type || '')}">${escapeHtml(label)}</span>
            ${pills}
            <span class="ml-2 ingest-status" data-status-for="${escapeHtml(ingestPathKey(path))}"></span>
          </div>
          ${summary ? `<p class="text-xs text-gray-400 mt-1 line-clamp-2 [overflow-wrap:anywhere]">${escapeHtml(summary)}</p>` : ''}
          ${chips.length ? `<div class="mt-2 flex flex-wrap gap-1">${chips.join('')}</div>` : ''}
        </div>
        <div class="flex space-x-1 ml-2">${actions}</div>
      </div>
      ${nested}
      ${warning}
    </div>`;
  },

  /** Scroll to a processor and pulse it, like a newly added Logstash plugin. */
  highlight(proc) {
    const path = ingestFindPath(proc);
    const card = path && document.querySelector(`.ingest-processor[data-path="${CSS.escape(ingestPathKey(path))}"]`);
    if (!card) return;
    card.classList.add('newly-added');
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    setTimeout(() => card.classList.remove('newly-added'), 2000);
  },

  toggleSection(button) {
    const expanded = button.getAttribute('aria-expanded') !== 'false';
    button.setAttribute('aria-expanded', String(!expanded));
    button.nextElementSibling.classList.toggle('hidden', expanded);
  },

  toggleSettings() {
    const button = ingestById('ingestSettingsToggle');
    const open = button.getAttribute('aria-expanded') !== 'true';
    button.setAttribute('aria-expanded', String(open));
    ingestById('ingestSettingsContent').classList.toggle('hidden', !open);
    ingestById('ingestSettingsIcon').classList.toggle('rotate-90', open);
    if (open) IngestState.metaEditor?.refresh();
  },

  /**
   * Parse the _meta box and show the result in its status line.
   *
   * @returns {{value: (Object|undefined)}|{error: string}} undefined when the box is empty.
   */
  readMeta() {
    const status = ingestById('ingestMetaStatus');
    const text = IngestState.metaEditor.getValue().trim();
    if (!text) {
      status.className = 'text-xs text-gray-400 truncate';
      status.textContent = 'No metadata';
      return { value: undefined };
    }
    try {
      const parsed = JSON.parse(text);
      if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('Metadata must be a JSON object');
      status.className = 'text-xs text-green-400 truncate';
      status.textContent = 'Valid JSON';
      status.title = '';
      return { value: parsed };
    } catch (error) {
      status.className = 'text-xs text-red-400 truncate';
      status.textContent = `Invalid JSON: ${error.message}`;
      status.title = error.message;
      return { error: error.message };
    }
  },

  formatMeta() {
    const meta = this.readMeta();
    if (meta.value !== undefined) IngestState.metaEditor.setValue(JSON.stringify(meta.value, null, 2));
  },

  /** Copy description, version, deprecated and _meta into the settings form, skipping the focused input. */
  fillSettings() {
    const pipeline = IngestState.pipeline;
    const set = (id, value) => {
      const input = ingestById(id);
      if (input && input !== document.activeElement) input.value = value;
    };
    set('ingestSettingDescription', pipeline.description ?? '');
    set('ingestSettingVersion', pipeline.version ?? '');
    const metaEditor = IngestState.metaEditor;
    if (metaEditor && !metaEditor.hasFocus()) {
      const text = pipeline._meta ? JSON.stringify(pipeline._meta, null, 2) : '';
      if (text !== metaEditor.getValue()) metaEditor.setValue(text);
      this.readMeta();
    }
    const deprecated = ingestById('ingestSettingDeprecated');
    if (deprecated) deprecated.checked = pipeline.deprecated === true;
  },

  applySettings() {
    const pipeline = IngestState.pipeline;
    const description = ingestById('ingestSettingDescription').value;
    const version = ingestById('ingestSettingVersion').value.trim();
    const assign = (key, value) => (value === undefined ? delete pipeline[key] : (pipeline[key] = value));

    assign('description', description || undefined);
    const versionValid = version === '' || Number.isInteger(Number(version));
    ingestById('ingestSettingVersion').classList.toggle('invalid', !versionValid);
    if (versionValid) assign('version', version === '' ? undefined : Number(version));
    assign('deprecated', ingestById('ingestSettingDeprecated').checked || undefined);
    const meta = this.readMeta();
    if (!meta.error) assign('_meta', meta.value);
    if (IngestState.mode === 'text') ingestEditor.setValue(JSON.stringify(pipeline, null, 2));
    ingestChanged();
  },
};

/** Called after every edit: re-check dirty state and drop test results, which no longer match. */
function ingestChanged({ keepResults = false } = {}) {
  const dirty = JSON.stringify(ingestClean(IngestState.pipeline)) !== IngestState.baseline;
  ingestById('ingestDirtyBadge')?.classList.toggle('hidden', !dirty);
  if (!keepResults) IngestTest.clearStatuses();
}

function ingestIsDirty() {
  return !ingestById('ingestDirtyBadge')?.classList.contains('hidden');
}

/** Keep IngestState.pipeline in step with the Text editor while it's valid. */
window.onIngestTextChange = function (parsed) {
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) return;
  IngestState.pipeline = parsed;
  IngestUI.fillSettings();
  ingestChanged();
};

/**
 * Switch between UI and Text mode. Leaving Text mode requires valid JSON.
 *
 * @param {'ui'|'text'} mode Target mode.
 */
window.ingestSwitchMode = function (mode) {
  if (mode === 'ui' && IngestState.mode === 'text') {
    const parsed = validateIngestJson();
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      showToast('Fix the JSON before switching to UI mode', 'error');
      return;
    }
    IngestState.pipeline = parsed;
  }
  IngestState.mode = mode;
  localStorage.setItem('lastIngestEditorMode', mode);
  ['ui', 'text'].forEach(name => {
    const button = ingestById(`${name}ModeBtn`);
    const active = name === mode;
    button.classList.toggle('bg-green-600', active);
    button.classList.toggle('text-white', active);
    button.classList.toggle('mode-toggle-active', active);
    button.classList.toggle('text-gray-300', !active);
    button.classList.toggle('hover:bg-gray-600', !active);
    button.setAttribute('aria-pressed', String(active));
    ingestById(`${name}ModeContainer`)?.classList.toggle('hidden', !active);
  });
  if (!ingestEditor) return;
  if (mode === 'text') {
    ingestEditor.setValue(JSON.stringify(IngestState.pipeline, null, 2));
    setTimeout(() => ingestEditor.refresh(), 0);
  } else {
    IngestUI.render();
  }
};

// ---------------------------------------------------------------------------
// Card actions, reordering

function ingestReplace(path, proc) {
  const parent = ingestGet(path.slice(0, -1));
  parent[path[path.length - 1]] = proc;
}

function ingestRemove(path) {
  const parent = ingestGet(path.slice(0, -1));
  const key = path[path.length - 1];
  if (Array.isArray(parent)) parent.splice(key, 1);
  else delete parent[key];
}

/** Remove a processor found by identity, and an on_failure list it leaves empty. */
function ingestRemoveObject(proc) {
  const path = ingestFindPath(proc);
  if (!path) return;
  ingestRemove(path);
  const listPath = path.slice(0, -1);
  if (listPath.length > 1 && listPath[listPath.length - 1] === 'on_failure' && !ingestGet(listPath).length) {
    delete ingestGet(listPath.slice(0, -1)).on_failure;
  }
}

/** Like the Logstash editor: the card goes in first, then its config opens; cancelling takes it out again. */
function ingestAddAt(target) {
  IngestPicker.show(type => {
    const config = target.condition ? { if: target.condition } : {};
    const placeholder = { [type]: { ...config } };
    if (target.slot) ingestReplace(target.slot, placeholder);
    else ingestList(target.list, true).splice(target.index, 0, placeholder);
    IngestUI.render();
    ingestChanged();
    IngestConfig.open(type, config, proc => ingestReplace(ingestFindPath(placeholder), proc), {
      isNew: true,
      onCancel: () => {
        ingestRemoveObject(placeholder);
        IngestUI.render();
        ingestChanged();
      },
    });
  });
}

async function ingestHandleAction(action, element) {
  const point = element.closest('.insertion-point');
  if (action === 'add' && point) {
    ingestAddAt(point.dataset.slot
      ? { slot: JSON.parse(point.dataset.slot) }
      : { list: JSON.parse(point.dataset.list), index: Number(point.dataset.index), condition: point.dataset.condition });
    return;
  }
  if (action.endsWith('-condition')) {
    ingestConditionAction(action, element.closest('.ingest-condition'));
    return;
  }
  const card = element.closest('[data-path]');
  if (!card) return;
  const path = JSON.parse(card.dataset.path);
  const proc = ingestGet(path);
  const type = ingestType(proc);
  if (action === 'edit') {
    IngestConfig.open(type, ingestConfigOf(proc), updated => ingestReplace(path, updated));
  } else if (action === 'move') {
    if (IngestMove.path) IngestMove.cancel();
    else IngestMove.start(path, 1, card);
  } else if (action === 'menu') {
    const menu = element.nextElementSibling;
    const open = menu.classList.contains('hidden');
    ingestCloseMenus();
    menu.classList.toggle('hidden', !open);
  } else if (action === 'duplicate') {
    const copy = JSON.parse(JSON.stringify(proc));
    ingestGet(path.slice(0, -1)).splice(path[path.length - 1] + 1, 0, copy);
    IngestUI.render();
    ingestChanged();
    IngestUI.highlight(copy);
  } else if (action === 'add-failure') {
    ingestAddAt({ list: [...path, type, 'on_failure'], index: 0 });
  } else if (action === 'delete') {
    const label = IngestState.catalog.processors[type]?.label || type || 'empty';
    const nested = Array.isArray(ingestConfigOf(proc).on_failure) || (type === 'foreach' && ingestConfigOf(proc).processor);
    const confirmed = await ConfirmationModal.show(
      `Remove the ${label} processor${nested ? ' and the processors nested in it' : ''}?`, 'Remove Processor', 'Remove');
    if (!confirmed) return;
    ingestRemove(path);
    IngestUI.render();
    ingestChanged();
  }
}

async function ingestConditionAction(action, block) {
  const listPath = JSON.parse(block.dataset.list);
  const start = Number(block.dataset.start);
  const end = Number(block.dataset.end);
  const list = ingestList(listPath);
  const members = list.slice(start, end);
  if (action === 'move-condition') {
    if (IngestMove.path) IngestMove.cancel();
    else IngestMove.start([...listPath, start], end - start, block);
    return;
  }
  if (action === 'edit-condition') {
    ingestEditCondition(block, members);
    return;
  }
  if (action === 'delete-condition') {
    const confirmed = await ConfirmationModal.show(
      `Remove this condition and the ${members.length === 1 ? 'processor' : `${members.length} processors`} in it?`, 'Remove Condition', 'Remove');
    if (!confirmed) return;
    list.splice(start, end - start);
  } else if (action === 'unwrap-condition') {
    members.forEach(proc => ingestSetCondition(proc, ''));
  }
  IngestUI.render();
  ingestChanged();
}

/** Edit a condition in place, like the Logstash editor; clearing it unwraps the processors. */
function ingestEditCondition(block, members) {
  const text = block.querySelector('.ingest-condition-text');
  if (text.querySelector('input')) return;
  const current = ingestCondition(members[0]);
  const input = document.createElement('input');
  input.type = 'text';
  input.value = current;
  input.className = 'ingest-input w-full text-xs font-mono py-0.5';
  input.setAttribute('aria-label', 'Condition');
  let cancelled = false;
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      input.blur();
    } else if (event.key === 'Escape') {
      event.stopPropagation();
      cancelled = true;
      input.blur();
    }
  });
  input.addEventListener('blur', () => {
    if (!input.isConnected) return;
    const value = input.value.trim();
    if (!cancelled && value !== current) {
      members.forEach(proc => ingestSetCondition(proc, value));
      ingestChanged();
    }
    IngestUI.render();
  });
  text.textContent = '';
  text.classList.add('flex-1');
  text.appendChild(input);
  input.focus();
  input.select();
}

function ingestCloseMenus() {
  document.querySelectorAll('.ingest-card-menu:not(.hidden)').forEach(menu => menu.classList.add('hidden'));
}

/**
 * Click-to-move, matching the Logstash editor (move_mode.js / move_mode.css): click a card's
 * handle, then click a gap to drop it there.
 */
const IngestMove = {
  path: null,
  count: 1,

  /** Start moving ``count`` processors from ``path`` (a whole condition block when count > 1). */
  start(path, count, element) {
    this.path = path;
    this.count = count;
    document.body.classList.add('move-mode');
    element.classList.add('component-moving');
    document.querySelectorAll('#uiModeContainer .insertion-point').forEach(point => {
      // Nothing moves into itself, and a foreach slot holds a single processor.
      point.classList.toggle('disabled', element.contains(point) || (count > 1 && !!point.dataset.slot));
    });
    const indicator = document.createElement('div');
    indicator.id = 'moveModeIndicator';
    indicator.className = 'move-mode-active';
    indicator.innerHTML = `<svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 8h16M4 16h16"/></svg>
      <span>Moving ${count > 1 ? 'condition' : 'processor'} - Click insertion point to drop</span>
      <button type="button" onclick="IngestMove.cancel()" class="ml-2 hover:text-gray-200" aria-label="Cancel move">
        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"/></svg>
      </button>`;
    document.body.appendChild(indicator);
  },

  cancel() {
    this.path = null;
    document.body.classList.remove('move-mode');
    ingestById('moveModeIndicator')?.remove();
    document.querySelectorAll('.component-moving').forEach(card => card.classList.remove('component-moving'));
    document.querySelectorAll('#uiModeContainer .insertion-point.disabled').forEach(point => point.classList.remove('disabled'));
  },

  /**
   * Drop on a gap. A processor takes the gap's condition (none outside a block); a moved
   * block keeps its own unless it lands inside another one.
   */
  drop(point) {
    if (point.classList.contains('disabled')) return;
    const count = this.count;
    const source = ingestGet(this.path.slice(0, -1));
    const sourceKey = this.path[this.path.length - 1];
    const moving = Array.isArray(source) ? source.slice(sourceKey, sourceKey + count) : [source[sourceKey]];
    const slot = point.dataset.slot ? JSON.parse(point.dataset.slot) : null;
    const slotParent = slot && ingestGet(slot.slice(0, -1));
    const target = slot ? null : ingestList(JSON.parse(point.dataset.list), true);
    const condition = point.dataset.condition;
    const newCondition = proc => (condition === undefined || (count > 1 && !condition) ? ingestCondition(proc) : condition) || null;
    let index = Number(point.dataset.index);
    this.cancel();
    const unchanged = moving.every(proc => newCondition(proc) === ingestCondition(proc));
    if (source === target && unchanged && (index === sourceKey || index === sourceKey + count)) return;
    if (source === target && sourceKey < index) index -= count;
    if (Array.isArray(source)) source.splice(sourceKey, count);
    else delete source[sourceKey];
    moving.forEach(proc => ingestSetCondition(proc, newCondition(proc)));
    if (slotParent) slotParent.processor = moving[0];
    else target.splice(index, 0, ...moving);
    IngestUI.render();
    ingestChanged();
    moving.forEach(proc => IngestUI.highlight(proc));
  },
};

// ---------------------------------------------------------------------------
// Processor picker

const IngestPicker = {
  category: 'All',
  onPick: null,

  show(onPick) {
    this.onPick = onPick;
    ingestById('processorSearch').value = '';
    this.category = 'All';
    this.render();
    ingestById('processorPickerModal').classList.remove('hidden');
    ingestById('processorSearch').focus();
  },

  hide() {
    ingestById('processorPickerModal').classList.add('hidden');
  },

  favorites() {
    try {
      return JSON.parse(localStorage.getItem('ingest_processor_favorites')) || {};
    } catch {
      return {};
    }
  },

  toggleFavorite(name) {
    const favorites = this.favorites();
    if (favorites[name]) delete favorites[name];
    else favorites[name] = true;
    localStorage.setItem('ingest_processor_favorites', JSON.stringify(favorites));
    this.render();
  },

  /** Matching processors, favorites first, then by label. */
  matches() {
    const query = ingestById('processorSearch').value.trim().toLowerCase();
    const favorites = this.favorites();
    return Object.entries(IngestState.catalog.processors)
      .filter(([name, def]) => this.category === 'All' || def.category === this.category)
      .filter(([name, def]) => !query || [name, def.label, def.description].some(text => (text || '').toLowerCase().includes(query)))
      .sort((a, b) => (Boolean(favorites[b[0]]) - Boolean(favorites[a[0]])) || a[1].label.localeCompare(b[1].label));
  },

  render() {
    ingestById('processorCategories').innerHTML = ['All', ...IngestState.catalog.categories].map(category => {
      const active = category === this.category;
      return `<button type="button" data-category="${escapeHtml(category)}" class="px-3 py-1 rounded-full text-xs font-medium ${active ? 'bg-blue-600 text-white' : 'bg-gray-700 text-gray-300 hover:bg-gray-600'}">${escapeHtml(category)}</button>`;
    }).join('');
    const matches = this.matches();
    const favorites = this.favorites();
    const star = name => `<button type="button" data-favorite="${escapeHtml(name)}" class="${favorites[name] ? 'text-yellow-400' : 'text-gray-400'} hover:text-yellow-400 transition-colors cursor-pointer" title="${favorites[name] ? 'Favorited (click to unfavorite)' : 'Click to favorite'}">
        <svg class="w-5 h-5" fill="${favorites[name] ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="${favorites[name] ? '0' : '2'}" viewBox="0 0 20 20"><path d="M9.049 2.927c.3-.921 1.603-.921 1.902 0l1.07 3.292a1 1 0 00.95.69h3.462c.969 0 1.371 1.24.588 1.81l-2.8 2.034a1 1 0 00-.364 1.118l1.07 3.292c.3.921-.755 1.688-1.54 1.118l-2.8-2.034a1 1 0 00-1.175 0l-2.8 2.034c-.784.57-1.838-.197-1.539-1.118l1.07-3.292a1 1 0 00-.364-1.118L2.98 8.72c-.783-.57-.38-1.81.588-1.81h3.461a1 1 0 00.951-.69l1.07-3.292z"/></svg>
      </button>`;
    const docs = def => (def.doc_url ? `<a href="${escapeHtml(def.doc_url)}" target="_blank" rel="noopener" class="text-gray-400 hover:text-white" title="Documentation">
        <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/></svg>
      </a>` : '');
    ingestById('processorGrid').innerHTML = matches.length ? matches.map(([name, def]) => `
      <div class="bg-gray-700 rounded-lg overflow-hidden hover:shadow-lg transition-shadow">
        <div class="p-4 h-full flex flex-col">
          <div class="flex justify-between items-start gap-2 mb-2">
            <div class="flex items-center gap-2 min-w-0">
              ${ingestIcon(def, 'w-6 h-6')}
              <h4 class="font-medium text-white">${escapeHtml(def.label)}</h4>
            </div>
            <div class="flex gap-1 shrink-0">
              <span class="text-xs px-2 py-1 rounded whitespace-nowrap ${ingestCategoryColor(def.category)}">${escapeHtml(def.category)}</span>
              ${def.deprecated ? '<span class="text-xs bg-red-500 text-white px-2 py-1 rounded">Deprecated</span>' : ''}
            </div>
          </div>
          <div class="text-xs font-mono text-gray-400 -mt-1 mb-2">${escapeHtml(name)}</div>
          <p class="text-sm text-gray-300 mb-3 flex-1">${ingestDocHtml(def.description)}</p>
          <div class="mt-auto pt-3 border-t border-gray-600">
            <div class="flex justify-between items-center">
              <button type="button" data-type="${escapeHtml(name)}" class="select-processor-btn px-3 py-1 bg-blue-600 text-white text-sm rounded hover:bg-blue-700">Add</button>
              <div class="flex items-center space-x-2">${star(name)}${docs(def)}</div>
            </div>
          </div>
        </div>
      </div>`).join('')
      : '<p class="col-span-full text-center text-sm text-gray-400 py-8">No processors match.</p>';
  },

  pick(type) {
    this.hide();
    this.onPick?.(type);
  },
};

// ---------------------------------------------------------------------------
// Processor config form

const IngestConfig = {
  state: null,

  /**
   * Open the generated form for a processor.
   *
   * Keys the catalog doesn't know are kept as they are. Processors missing from the catalog
   * are edited as one JSON object.
   *
   * @param {string} type Processor type, e.g. 'set'.
   * @param {Object} config Current config ({} for a new processor).
   * @param {Function} onSave Receives the new processor object, e.g. {set: {...}}.
   * @param {Object} [options] ``isNew`` highlights the card after saving; ``onCancel`` runs on Cancel.
   */
  open(type, config, onSave, { isNew = false, onCancel = null } = {}) {
    const def = IngestState.catalog.processors[type];
    this.state = { type, config, onSave, def, isNew, onCancel };
    ingestById('processorConfigTitle').textContent = `${def?.label || type} processor`;
    ingestById('processorConfigDescription').innerHTML = ingestDocHtml(def?.description || 'This processor isn\'t in the catalog. Edit its configuration as JSON.');
    const docs = ingestById('processorConfigDocs');
    docs.classList.toggle('hidden', !def?.doc_url);
    docs.href = def?.doc_url || '#';

    const form = ingestById('processorConfigForm');
    if (!def) {
      form.innerHTML = this.fieldHtml({ name: '__config', label: 'Configuration', widget: 'json', required: false }, config);
    } else {
      const fields = def.fields.filter(field => !['processor', 'processors'].includes(field.widget));
      const required = fields.filter(field => field.required);
      const optional = fields.filter(field => !field.required);
      const known = new Set([...def.fields, ...IngestState.catalog.common].map(field => field.name).concat('on_failure'));
      const extra = Object.keys(config).filter(key => !known.has(key));
      const group = (title, list) => (list.length ? `<section><h4 class="text-xs font-semibold uppercase tracking-wide text-gray-400 mb-3">${title}</h4><div class="space-y-4">${list.map(field => this.fieldHtml(field, config[field.name])).join('')}</div></section>` : '');
      form.innerHTML = group('Required', required) + group('Optional', optional) + group('Common settings', IngestState.catalog.common)
        + (extra.length ? `<p class="text-xs text-gray-400">Also kept as is (edit in Text mode): ${extra.map(key => `<code>${escapeHtml(key)}</code>`).join(', ')}</p>` : '');
    }
    ingestById('processorConfigModal').classList.remove('hidden');
    form.querySelector('input, textarea, select')?.focus();
  },

  fieldHtml(field, value) {
    const label = field.label || ingestHumanize(field.name);
    const fallback = field.default !== undefined ? ingestFormat(field.default, 80) : '';
    const placeholder = fallback ? `Default: ${fallback}` : '';
    const attrs = `class="ingest-input" data-input placeholder="${escapeHtml(placeholder)}"`;
    const has = value !== undefined;
    let input;
    switch (field.widget) {
      case 'boolean':
      case 'select': {
        const options = field.widget === 'boolean' ? ['true', 'false'] : [...(field.options || [])];
        const current = has ? String(value) : '';
        if (current && !options.includes(current)) options.push(current);
        const blank = fallback ? `Default (${fallback})` : field.required ? 'Select…' : 'Not set';
        input = `<select class="ingest-input" data-input><option value="">${escapeHtml(blank)}</option>${options.map(option => `<option value="${escapeHtml(option)}"${option === current ? ' selected' : ''}>${escapeHtml(option)}</option>`).join('')}</select>`;
        break;
      }
      case 'multiselect': {
        const selected = new Set(Array.isArray(value) ? value : has ? [value] : []);
        input = `<div class="flex flex-wrap gap-3" data-input>${(field.options || []).map(option => `<label class="flex items-center gap-1.5 text-sm text-gray-300"><input type="checkbox" class="checkbox checkbox-xs" value="${escapeHtml(option)}"${selected.has(option) ? ' checked' : ''}>${escapeHtml(option)}</label>`).join('')}</div>`;
        break;
      }
      case 'number':
        input = `<input type="number" step="any" ${attrs} value="${has ? escapeHtml(String(value)) : ''}">`;
        break;
      case 'painless':
        input = `<textarea rows="${field.name === 'if' ? 2 : 8}" spellcheck="false" ${attrs.replace('ingest-input', 'ingest-input font-mono text-sm')}>${has ? escapeHtml(typeof value === 'string' ? value : JSON.stringify(value)) : ''}</textarea>`;
        break;
      case 'json':
        input = `<textarea rows="${field.name === '__config' ? 14 : 5}" spellcheck="false" ${attrs.replace('ingest-input', 'ingest-input font-mono text-xs')}>${has ? escapeHtml(JSON.stringify(value, null, 2)) : ''}</textarea>`;
        break;
      case 'list':
      case 'fields':
        input = `<textarea rows="3" spellcheck="false" ${attrs.replace(/placeholder="[^"]*"/, `placeholder="${escapeHtml(placeholder || 'One per line')}"`)}>${has ? escapeHtml((Array.isArray(value) ? value : [value]).join('\n')) : ''}</textarea>`;
        break;
      case 'value': {
        const json = has && typeof value !== 'string';
        input = `<div class="flex gap-3 items-center"><input type="text" ${attrs} value="${has ? escapeHtml(json ? JSON.stringify(value) : value) : ''}">
          <label class="flex items-center gap-1.5 text-xs text-gray-400 shrink-0" title="Parse the value as JSON (numbers, booleans, arrays, objects)"><input type="checkbox" class="checkbox checkbox-xs" data-json${json ? ' checked' : ''}>JSON</label></div>`;
        break;
      }
      default:
        input = `<input type="text" ${attrs} value="${has ? escapeHtml(String(value)) : ''}">`;
    }
    const hint = ['list', 'fields'].includes(field.widget) ? ' <span class="text-gray-500">(one per line)</span>' : '';
    return `<div class="ingest-field" data-name="${escapeHtml(field.name)}" data-widget="${field.widget}" data-required="${field.required ? '1' : ''}">
      <label class="flex items-baseline gap-2 text-sm font-medium text-gray-300 mb-1">${escapeHtml(label)}${field.required ? '<span class="text-red-400">*</span>' : ''}
        ${field.name === '__config' ? '' : `<code class="text-xs font-normal text-gray-500">${escapeHtml(field.name)}</code>`}${hint}</label>
      ${input}
      ${field.description ? `<p class="mt-1 text-xs text-gray-400">${ingestDocHtml(field.description)}</p>` : ''}
      <p class="ingest-field-error hidden mt-1 text-xs text-red-400"></p>
    </div>`;
  },

  /** Read one form row. Returns {value} (undefined means unset) or {error}. */
  read(row) {
    const widget = row.dataset.widget;
    const input = row.querySelector('[data-input]');
    const raw = input.value ?? '';
    const lines = () => raw.split('\n').map(line => line.trim()).filter(Boolean);
    switch (widget) {
      case 'boolean':
        return { value: raw === '' ? undefined : raw === 'true' };
      case 'select':
        return { value: raw === '' ? undefined : raw };
      case 'multiselect': {
        const checked = [...input.querySelectorAll('input:checked')].map(box => box.value);
        return { value: checked.length ? checked : undefined };
      }
      case 'number':
        if (raw.trim() === '') return { value: undefined };
        return Number.isNaN(Number(raw)) ? { error: 'Must be a number' } : { value: Number(raw) };
      case 'painless':
        return { value: raw.trim() === '' ? undefined : raw };
      case 'list':
        return { value: lines().length ? lines() : undefined };
      case 'fields': {
        const values = lines();
        return { value: values.length === 0 ? undefined : values.length === 1 ? values[0] : values };
      }
      case 'json':
      case 'value': {
        if (raw.trim() === '') return { value: undefined };
        if (widget === 'value' && !row.querySelector('[data-json]').checked) return { value: raw };
        try {
          return { value: JSON.parse(raw) };
        } catch (error) {
          return { error: `Invalid JSON: ${error.message}` };
        }
      }
      default:
        return { value: raw.trim() === '' ? undefined : raw.trim() };
    }
  },

  save() {
    const { type, config, onSave } = this.state;
    const next = { ...config };
    let firstError = null;
    ingestById('processorConfigForm').querySelectorAll('.ingest-field').forEach(row => {
      const result = this.read(row);
      const error = result.error || (row.dataset.required && result.value === undefined ? 'Required' : null);
      const message = row.querySelector('.ingest-field-error');
      message.textContent = error || '';
      message.classList.toggle('hidden', !error);
      row.querySelector('[data-input]').classList.toggle('invalid', Boolean(error));
      if (error) {
        firstError = firstError || row;
        return;
      }
      if (row.dataset.name === '__config') {
        Object.keys(next).forEach(key => delete next[key]);
        Object.assign(next, result.value || {});
      } else if (result.value === undefined) {
        delete next[row.dataset.name];
      } else {
        next[row.dataset.name] = result.value;
      }
    });
    if (firstError) {
      firstError.scrollIntoView({ block: 'center', behavior: 'smooth' });
      return;
    }
    const proc = { [type]: JSON.parse(JSON.stringify(next)) };
    this.hide();
    onSave(proc);
    IngestUI.render();
    ingestChanged();
    if (this.state.isNew) IngestUI.highlight(proc);
  },

  cancel() {
    this.hide();
    this.state?.onCancel?.();
  },

  hide() {
    ingestById('processorConfigModal').classList.add('hidden');
  },
};

// ---------------------------------------------------------------------------
// Save

function ingestCsrfToken() {
  return document.querySelector('[name=csrfmiddlewaretoken]')?.value
    || document.cookie.split('; ').find(row => row.startsWith('csrftoken='))?.split('=')[1] || '';
}

async function ingestPostJson(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': ingestCsrfToken() },
    body: JSON.stringify(body),
  });
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = { success: false, error: text || `Request failed (${response.status})` };
  }
  if (!response.ok && data.success !== false) data = { success: false, error: data.error || `Request failed (${response.status})` };
  return data;
}

function ingestCurrent() {
  if (IngestState.mode === 'text') {
    const parsed = validateIngestJson();
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      showToast('Fix the JSON first', 'error');
      return null;
    }
    IngestState.pipeline = parsed;
  }
  return ingestClean(IngestState.pipeline);
}

const IngestSave = {
  open() {
    const pipeline = ingestCurrent();
    if (!pipeline) return;
    ingestById('ingestSaveRequest').textContent = `PUT _ingest/pipeline/${IngestState.name}\n${JSON.stringify(pipeline, null, 2)}`;
    ingestById('ingestSaveModal').classList.remove('hidden');
  },

  hide() {
    ingestById('ingestSaveModal').classList.add('hidden');
  },

  async save() {
    const pipeline = ingestCurrent();
    if (!pipeline) return;
    const button = ingestById('ingestSaveConfirm');
    button.disabled = true;
    button.textContent = 'Saving…';
    try {
      const data = await ingestPostJson(ingestById('ingestEditor').dataset.saveUrl,
        { es_id: IngestState.esId, name: IngestState.name, pipeline });
      if (!data.success) {
        showToast(data.error || 'Save failed', 'error');
        return;
      }
      IngestState.baseline = JSON.stringify(pipeline);
      ingestChanged({ keepResults: true });
      this.hide();
      showToast(data.message || 'Saved', 'success');
    } catch (error) {
      showToast(`Save failed: ${error.message}`, 'error');
    } finally {
      button.disabled = false;
      button.textContent = 'Save Pipeline';
    }
  },
};

// ---------------------------------------------------------------------------
// Test pipeline (verbose _simulate)

const IngestTest = {
  docs: null,
  result: null,
  tags: {},
  docIndex: 0,

  storageKey() {
    return `ingestTestDocs:${IngestState.esId}:${IngestState.name}`;
  },

  open() {
    const textarea = ingestById('ingestTestDocs');
    if (!textarea.value) {
      textarea.value = localStorage.getItem(this.storageKey())
        || JSON.stringify([{ _index: 'index', _id: 'id', _source: { message: 'example' } }], null, 2);
    }
    ingestById('ingestTestModal').classList.remove('hidden');
  },

  hide() {
    ingestById('ingestTestModal').classList.add('hidden');
  },

  /**
   * Parse the documents box. Bare objects become {_source: object}, and one object becomes a list.
   *
   * @returns {Array|null} Documents for _simulate, or null after showing the error.
   */
  parseDocs() {
    const error = ingestById('ingestTestDocsError');
    error.classList.add('hidden');
    try {
      let docs = JSON.parse(ingestById('ingestTestDocs').value);
      if (!Array.isArray(docs)) docs = [docs];
      if (!docs.length || docs.some(doc => !doc || typeof doc !== 'object' || Array.isArray(doc))) throw new Error('Expected one or more document objects');
      return docs.map(doc => ('_source' in doc ? doc : { _source: doc }));
    } catch (parseError) {
      error.textContent = parseError.message;
      error.classList.remove('hidden');
      return null;
    }
  },

  /** Copy the pipeline with every processor tagged lsui:<n> so results map back to card paths. */
  tagged(pipeline) {
    const copy = JSON.parse(JSON.stringify(pipeline));
    this.tags = {};
    let counter = 0;
    const walk = (proc, path) => {
      const type = ingestType(proc);
      const config = ingestConfigOf(proc);
      const tag = `lsui:${counter++}`;
      this.tags[tag] = { path, tag: config.tag };
      if (type) proc[type] = { ...config, tag };
      (config.on_failure || []).forEach((child, index) => walk(child, [...path, type, 'on_failure', index]));
      if (type === 'foreach' && config.processor) walk(proc[type].processor, [...path, 'foreach', 'processor']);
    };
    (copy.processors || []).forEach((proc, index) => walk(proc, ['processors', index]));
    (copy.on_failure || []).forEach((proc, index) => walk(proc, ['on_failure', index]));
    return copy;
  },

  async run() {
    const pipeline = ingestCurrent();
    const docs = this.parseDocs();
    if (!pipeline || !docs) return;
    localStorage.setItem(this.storageKey(), ingestById('ingestTestDocs').value);
    const button = ingestById('ingestTestRun');
    button.disabled = true;
    button.textContent = 'Running…';
    try {
      const data = await ingestPostJson(ingestById('ingestEditor').dataset.simulateUrl,
        { es_id: IngestState.esId, pipeline: this.tagged(pipeline), docs });
      if (!data.success) {
        this.result = null;
        ingestById('ingestTestOutput').textContent = data.error || 'Simulation failed';
        ingestById('ingestTestOutput').classList.replace('text-green-400', 'text-red-400');
        return;
      }
      this.docs = docs;
      this.result = this.untag(data.result);
      this.docIndex = 0;
      this.renderOutput();
      this.applyStatuses();
    } catch (error) {
      showToast(`Simulation failed: ${error.message}`, 'error');
    } finally {
      button.disabled = false;
      button.textContent = 'Run Pipeline';
    }
  },

  /** Put the user's own tags back in the results, keeping the path for each result. */
  untag(result) {
    (result.docs || []).forEach(doc => (doc.processor_results || []).forEach(entry => {
      const mapped = this.tags[entry.tag];
      if (!mapped) return;
      Object.defineProperty(entry, 'path', { value: mapped.path, enumerable: false });
      if (mapped.tag === undefined) delete entry.tag;
      else entry.tag = mapped.tag;
    }));
    return result;
  },

  renderOutput() {
    const output = ingestById('ingestTestOutput');
    output.classList.replace('text-red-400', 'text-green-400');
    const docs = this.result?.docs || [];
    const select = ingestById('ingestTestDocSelect');
    select.classList.toggle('hidden', docs.length < 2);
    select.innerHTML = docs.map((_, index) => `<option value="${index}"${index === this.docIndex ? ' selected' : ''}>Document ${index + 1}</option>`).join('');
    const doc = docs[this.docIndex];
    if (!doc) {
      output.textContent = JSON.stringify(this.result, null, 2);
      return;
    }
    const results = doc.processor_results || [];
    const last = results[results.length - 1];
    const final = [...results].reverse().find(entry => entry.doc)?.doc;
    if (results.some(entry => entry.status === 'dropped')) output.textContent = '// The document was dropped.';
    else if (last?.status === 'error') output.textContent = `// The pipeline failed:\n${JSON.stringify(last.error, null, 2)}`;
    else output.textContent = JSON.stringify(final || doc.doc || doc, null, 2);
  },

  selectDoc(index) {
    this.docIndex = Number(index);
    this.renderOutput();
    this.applyStatuses();
  },

  /** The status of each card for the selected document; a later run of the same processor (foreach) wins unless an earlier one failed. */
  statuses() {
    const results = this.result?.docs?.[this.docIndex]?.processor_results || [];
    const map = {};
    results.forEach((entry, index) => {
      if (!entry.path) return;
      const key = ingestPathKey(entry.path);
      if (map[key]?.status.startsWith('error')) return;
      const ownHandlers = ingestConfigOf(ingestGet(entry.path)).on_failure;
      const handled = entry.status === 'error' && Array.isArray(ownHandlers) && ownHandlers.length > 0;
      map[key] = { status: handled ? 'error_handled' : entry.status, index };
    });
    return map;
  },

  applyStatuses() {
    const map = this.statuses();
    document.querySelectorAll('[data-status-for]').forEach(slot => {
      const found = map[slot.dataset.statusFor];
      const style = found && INGEST_STATUS_STYLES[found.status];
      slot.innerHTML = style
        ? `<button type="button" data-action="result" data-result="${found.index}" class="text-[11px] px-2 py-0.5 rounded-full border ${style[1]} hover:brightness-125" title="Show this processor's input and output">${style[0]}</button>`
        : '';
    });
  },

  clearStatuses() {
    if (!this.result) return;
    this.result = null;
    document.querySelectorAll('[data-status-for]').forEach(slot => (slot.innerHTML = ''));
  },

  clearResults() {
    this.clearStatuses();
    ingestById('ingestTestOutput').textContent = 'Run the pipeline to see the output.';
    ingestById('ingestTestDocSelect').classList.add('hidden');
  },

  showResult(index) {
    const doc = this.result?.docs?.[this.docIndex];
    const results = doc?.processor_results || [];
    const entry = results[index];
    if (!entry) return;
    const before = results.slice(0, index).reverse().find(previous => previous.doc)?.doc || this.docs[this.docIndex];
    const type = entry.processor_type;
    const status = this.statuses()[ingestPathKey(entry.path)]?.status || entry.status;
    ingestById('ingestResultTitle').textContent = `${IngestState.catalog.processors[type]?.label || type} · ${INGEST_STATUS_STYLES[status]?.[0] || status}`;
    const pane = (title, color, body) => `<div class="flex flex-col min-h-0 border-gray-700 md:border-r last:border-r-0">
      <div class="px-4 py-2 bg-gray-900/50 text-xs font-semibold ${color}">${title}</div>
      <pre class="m-4 p-3 bg-gray-900 rounded text-xs font-mono text-green-400 whitespace-pre-wrap overflow-auto">${escapeHtml(body)}</pre></div>`;
    const after = entry.status.startsWith('error')
      ? pane('Error', 'text-red-400', JSON.stringify(entry.error, null, 2))
      : entry.status === 'skipped' ? pane('Skipped', 'text-gray-400', `The condition was false:\n${entry.if?.condition || ''}`)
      : entry.status === 'dropped' ? pane('Dropped', 'text-amber-400', 'The document was dropped.')
      : pane('After', 'text-purple-400', JSON.stringify(entry.doc, null, 2));
    ingestById('ingestResultBody').innerHTML = pane('Before', 'text-blue-400', JSON.stringify(before, null, 2)) + after;
    ingestById('ingestResultModal').classList.remove('hidden');
  },

  hideResult() {
    ingestById('ingestResultModal').classList.add('hidden');
  },
};

// ---------------------------------------------------------------------------

document.addEventListener('DOMContentLoaded', () => {
  const root = ingestById('ingestEditor');
  const container = ingestById('uiModeContainer');
  const catalogScript = ingestById('ingest-processor-catalog');
  if (!root || !container || !catalogScript) return;

  IngestState.catalog = JSON.parse(catalogScript.textContent);
  IngestState.esId = root.dataset.esId;
  IngestState.name = root.dataset.pipeline;
  IngestState.imagesUrl = root.dataset.imagesUrl || IngestState.imagesUrl;
  try {
    IngestState.pipeline = JSON.parse(JSON.parse(ingestById('ingest-pipeline-json').textContent) || '{}');
  } catch {
    IngestState.pipeline = {};
  }
  IngestState.baseline = JSON.stringify(ingestClean(IngestState.pipeline));

  container.addEventListener('click', event => {
    const point = event.target.closest('.insertion-point');
    if (IngestMove.path && point) {
      event.stopPropagation();
      IngestMove.drop(point);
      return;
    }
    const target = event.target.closest('[data-action]');
    if (!target) return;
    if (!target.closest('.ingest-card-menu') && target.dataset.action !== 'menu') ingestCloseMenus();
    if (target.dataset.action === 'result') IngestTest.showResult(Number(target.dataset.result));
    else ingestHandleAction(target.dataset.action, target);
    if (target.closest('.ingest-card-menu')) ingestCloseMenus();
  });
  container.addEventListener('dblclick', event => {
    const item = event.target.closest('.ingest-processor, .ingest-condition');
    if (!item || event.target.closest('[data-action], input') || IngestMove.path) return;
    ingestHandleAction(item.classList.contains('ingest-condition') ? 'edit-condition' : 'edit', item);
  });
  document.addEventListener('click', event => {
    if (!event.target.closest('[data-action="menu"], .ingest-card-menu')) ingestCloseMenus();
  });

  ingestById('processorCategories').addEventListener('click', event => {
    const button = event.target.closest('[data-category]');
    if (!button) return;
    IngestPicker.category = button.dataset.category;
    IngestPicker.render();
  });
  ingestById('processorGrid').addEventListener('click', event => {
    const favorite = event.target.closest('[data-favorite]');
    if (favorite) {
      IngestPicker.toggleFavorite(favorite.dataset.favorite);
      return;
    }
    const button = event.target.closest('.select-processor-btn');
    if (button) IngestPicker.pick(button.dataset.type);
  });
  ingestById('processorSearch').addEventListener('keydown', event => {
    if (event.key !== 'Enter') return;
    event.preventDefault();
    const first = IngestPicker.matches()[0];
    if (first) IngestPicker.pick(first[0]);
  });

  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    const open = ['ingestResultModal', 'processorConfigModal', 'processorPickerModal', 'ingestSaveModal', 'ingestTestModal']
      .map(ingestById).find(modal => modal && !modal.classList.contains('hidden'));
    if (open?.id === 'processorConfigModal') {
      // base.js would just hide it, leaving the new placeholder card behind.
      event.stopPropagation();
      IngestConfig.cancel();
    } else if (open) open.classList.add('hidden');
    else if (IngestMove.path) IngestMove.cancel();
    ingestCloseMenus();
  }, true);
  window.addEventListener('beforeunload', event => {
    if (!ingestIsDirty()) return;
    event.preventDefault();
    event.returnValue = '';
  });

  IngestState.metaEditor = CodeMirror.fromTextArea(ingestById('ingestSettingMeta'), {
    mode: 'ingest-json', indentUnit: 2, tabSize: 2, indentWithTabs: false, lineWrapping: true,
  });
  let metaPending = null;
  IngestState.metaEditor.on('change', (editor, change) => {
    if (change.origin === 'setValue') return;
    clearTimeout(metaPending);
    metaPending = setTimeout(() => IngestUI.applySettings(), 250);
  });

  IngestUI.fillSettings();
  ingestSwitchMode(localStorage.getItem('lastIngestEditorMode') === 'text' ? 'text' : 'ui');
});
