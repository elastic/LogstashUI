/*
 * Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
 * or more contributor license agreements. Licensed under the Elastic License;
 * you may not use this file except in compliance with the Elastic License.
 */

// Ingest pipeline editor: Text mode is a JSON editor over the pipeline definition.
// Follows the Logstash editor's Text mode (CodeMirror, toolbar, fullscreen).

let ingestEditor = null;
let ingestErrorLine = null;

// Only CodeMirror core is vendored, so JSON gets a small tokenizer: keys, strings, numbers, atoms, brackets.
CodeMirror.defineMode('ingest-json', () => ({
  token(stream) {
    if (stream.eatSpace()) return null;
    if (stream.match(/^"(?:[^"\\]|\\.)*"?/)) return stream.match(/^\s*:/, false) ? 'property' : 'string';
    if (stream.match(/^-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/)) return 'number';
    if (stream.match(/^(?:true|false|null)\b/)) return 'atom';
    return '{}[]'.includes(stream.next()) ? 'bracket' : null;
  },
}));

/**
 * Parse the editor's text and report the result in the toolbar.
 *
 * @returns {Object|null} The parsed pipeline, or null when the JSON is invalid.
 */
function validateIngestJson() {
  const status = document.getElementById('jsonStatus');
  if (ingestErrorLine !== null) {
    ingestEditor.removeLineClass(ingestErrorLine, 'background', 'json-error-line');
    ingestErrorLine = null;
  }
  try {
    const parsed = JSON.parse(ingestEditor.getValue());
    const count = Array.isArray(parsed?.processors) ? parsed.processors.length : 0;
    status.className = 'text-sm text-green-400 truncate';
    status.title = '';
    status.textContent = `Valid JSON · ${count} processor${count === 1 ? '' : 's'}`;
    return parsed;
  } catch (error) {
    const line = jsonErrorLine(error.message);
    if (line !== null) {
      ingestErrorLine = line;
      ingestEditor.addLineClass(line, 'background', 'json-error-line');
    }
    status.className = 'text-sm text-red-400 truncate';
    status.textContent = `Invalid JSON${line !== null ? ` on line ${line + 1}` : ''}: ${error.message}`;
    status.title = error.message;
    return null;
  }
}

// Browsers report either "line N" or "position N" in JSON.parse errors; returns a 0-based line.
function jsonErrorLine(message) {
  const lineMatch = message.match(/line (\d+)/);
  if (lineMatch) return Number(lineMatch[1]) - 1;
  const positionMatch = message.match(/position (\d+)/);
  return positionMatch ? ingestEditor.posFromIndex(Number(positionMatch[1])).line : null;
}

/** Re-indent the JSON with two spaces; does nothing while it's invalid. */
window.formatIngestJson = function () {
  const parsed = validateIngestJson();
  if (parsed !== null) ingestEditor.setValue(JSON.stringify(parsed, null, 2));
};

let ingestFullscreen = false;

/** Toggle the editor between its panel and the full window, like the Logstash Text mode. */
window.toggleIngestFullscreen = function () {
  const container = document.getElementById('textEditorContainer');
  const btn = document.getElementById('textFullscreenBtn');
  ingestFullscreen = !ingestFullscreen;
  Object.assign(container.style, ingestFullscreen
    ? { position: 'fixed', top: '0', left: '0', right: '0', bottom: '0', zIndex: '9999', backgroundColor: '#1a1d23' }
    : { position: '', top: '', left: '', right: '', bottom: '', zIndex: '', backgroundColor: '' });
  btn.innerHTML = ingestFullscreen
    ? '<svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>'
    : '<svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 8V4m0 0h4M4 4l5 5m11-1V4m0 0h-4m4 0l-5 5M4 16v4m0 0h4m-4 0l5-5m11 5l-5-5m5 5v-4m0 4h-4"></path></svg>';
  btn.title = ingestFullscreen ? 'Exit fullscreen' : 'Toggle fullscreen';
  setTimeout(() => ingestEditor.refresh(), 100);
};

document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && ingestFullscreen) toggleIngestFullscreen();
});

document.addEventListener('DOMContentLoaded', () => {
  const textarea = document.getElementById('ingestPipelineTextEditor');
  if (!textarea) return;
  textarea.value = JSON.parse(document.getElementById('ingest-pipeline-json').textContent) || '';
  ingestEditor = CodeMirror.fromTextArea(textarea, {
    mode: 'ingest-json',
    lineNumbers: true,
    indentUnit: 2,
    tabSize: 2,
    indentWithTabs: false,
    lineWrapping: true,
  });
  let pending = null;
  ingestEditor.on('change', () => {
    clearTimeout(pending);
    pending = setTimeout(() => window.onIngestTextChange?.(validateIngestJson()), 250);
  });
  validateIngestJson();
});
