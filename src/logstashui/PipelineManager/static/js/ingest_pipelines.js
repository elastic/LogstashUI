/*
 * Copyright Elasticsearch B.V. and/or licensed to Elasticsearch B.V. under one
 * or more contributor license agreements. Licensed under the Elastic License;
 * you may not use this file except in compliance with the Elastic License.
 */

// Elastic Ingest Pipelines tab: card search, filters, and expandable card details.
// Everything is scoped by connection id because several rows can be expanded.

/**
 * Apply the search box and the Managed/Deprecated toggles.
 *
 * Filtered-out pipelines are hidden in every call tree, and a card is hidden
 * when none of its entry pipelines are left.
 *
 * @param {string} esId Connection pk.
 */
window.ingestFilter = function (esId) {
  const grid = document.getElementById(`ingestGrid-${esId}`);
  if (!grid) return;
  const needle = document.getElementById(`ingestSearch-${esId}`).value.trim().toLowerCase();
  const showManaged = document.getElementById(`ingestShowManaged-${esId}`).checked;
  const showDeprecated = document.getElementById(`ingestShowDeprecated-${esId}`).checked;
  const allowed = kind => (showManaged || !kind.includes('managed'))
    && (showDeprecated || !kind.includes('deprecated'));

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
  // Square the panel's top corner where the card meets the grid edge, so the two read as one shape.
  const cardBox = card.getBoundingClientRect();
  const gridBox = card.parentElement.getBoundingClientRect();
  const edges = [];
  if (cardBox.left - gridBox.left < 1) edges.push('left');
  if (gridBox.right - cardBox.right < 1) edges.push('right');
  panel.dataset.edge = edges.join(' ');
}
