// Help (route #/guide, the name old links use): local Markdown pages from GET /api/guide, rendered without
// network access, and the tutorial replay.

import { api, get } from '../api.js';
import { h, titleRow } from '../ui.js';
import { renderMarkdown } from '../md.js';
import { startTour } from '../tour.js';

export async function render(main, params) {
  const back = history.state?.y;                 // Back: the router returns to where the page was left
  const focusBefore = document.activeElement;
  const pages = (await get('/guide')).pages || [];
  const slug = params[0] || (pages[0] && pages[0].slug);
  const known = new Set(pages.map((p) => p.slug));
  const linkFor = (href) => {
    const m = href.match(/^(?:\.\/)?([\w-]+)\.md(#.*)?$/);
    if (m && known.has(m[1])) return `#/guide/${m[1]}`;
    if (href.startsWith('#/')) return href;
    return href.startsWith('#') ? `#/guide/${slug}` : '#/guide';
  };
  const article = h('article');
  const replay = h('button', { type: 'button', class: 'btn', help: 'Show the guided tour of every screen again.' }, 'Replay tutorial');
  replay.addEventListener('click', () => startTour());
  main.append(titleRow('Help', 'Choose a topic or replay the tutorial. These pages work offline.', replay),
    h('div', { id: 'guide-main', class: 'guide-layout' },
      h('nav', { class: 'panel', 'aria-label': 'Help pages' }, h('ul', {}, pages.map((p) => h('li', {},
        h('a', { href: `#/guide/${p.slug}`, 'aria-current': p.slug === slug ? 'page' : null, help: `Read the ${p.title} page.` }, p.title))))),
      h('div', { class: 'panel' }, article)));
  if (!slug) { article.append(h('p', { class: 'muted' }, 'No help pages are installed.')); return; }
  try {
    article.append(renderMarkdown(await api(`/guide/${encodeURIComponent(slug)}`, { raw: true }), linkFor));
  } catch (e) {
    article.append(h('p', { class: 'error' }, `This page could not load: ${e.message}`));
  }
  // On phones the complete list of topics sits above the article.
  if (params[0] && !back && matchMedia('(max-width: 960px)').matches && main.isConnected
      && document.activeElement === focusBefore && !document.querySelector('.tour-layer')) {
    const start = article.querySelector('h2') || article;
    start.tabIndex = -1;
    start.focus({ preventScroll: true });
    article.parentElement.scrollIntoView({ block: 'start' });
  }
}
