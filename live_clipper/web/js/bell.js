// Top-bar bell: clips whose subtitles wait for a person before they can be posted. Opening or closing it
// changes nothing; the check itself is made on the clip page, for the version shown there.

import { get } from './api.js';
import { clear, fmtTime, h } from './ui.js';

// "At 12.3 s"; the original time when a trim cut that moment away, or when the clip may have been trimmed since
export const when = (f) => (f.at != null ? `At ${Number(f.at).toFixed(1)} s`
  : f.known_clock === false ? `Near ${Number(f.start).toFixed(1)} s of the clip as first cut (a trim may have moved it)`
    : `At ${Number(f.start).toFixed(1)} s of the clip as first cut (since trimmed away)`);

export function initBell() {
  const btn = document.getElementById('review-bell');
  const panel = document.getElementById('review-panel');
  if (!btn || !panel) return;
  const count = btn.querySelector('.bell-count');
  let items = null;          // the last list the server gave; null until the first answer
  let failed = false;
  let shownKey = '';         // what the panel shows now: unchanged answers leave it (and focus, scroll) alone
  let seq = 0;               // only the newest answer counts: a slow older one never brings back a cleared count

  const isOpen = () => !panel.hidden;

  function fill() {
    const key = JSON.stringify([items, failed]);
    if (key === shownKey && panel.childElementCount) return;
    shownKey = key;
    const focused = panel.contains(document.activeElement);
    const parts = [h('h2', { id: 'review-title', tabindex: '-1' }, 'Subtitles to check')];
    if (failed) {
      const retry = h('button', { type: 'button', class: 'btn small' }, 'Try again');
      retry.addEventListener('click', () => refresh());
      parts.push(h('p', { role: 'alert' }, items ? 'Could not refresh this list; it shows what was last loaded.'
        : 'Could not load this list.'), retry);
    }
    if (items && items.length) {
      parts.push(h('p', { class: 'small' }, 'These subtitles need a look: words that may have been repeated by '
        + 'mistake, or a subtitle that would sit under the buttons or caption a platform adds. Open the clip to check '
        + 'them; it is not posted until you do.'));
      parts.push(h('ul', { class: 'bell-list' }, items.map((it) => h('li', {},
        h('p', { class: 'bell-title' }, it.title),
        h('p', { class: 'small' }, `${it.channel ? `${it.channel} · ` : ''}${fmtTime(it.created_at)}`),
        h('p', {}, (it.findings || []).map((f) => `${when(f)}: "${f.phrase}" ${f.kind === 'fit'
          ? 'does not fit inside the area platforms leave free' : `heard ${f.copies} times`}.`).join(' ')),
        it.has_video === false ? h('p', { class: 'small' }, 'No finished video yet: it can be checked once it is made.')
          : null,
        h('a', { class: 'btn small', href: it.link }, 'Open clip')))));
    } else if (items) {
      parts.push(h('p', {}, 'Nothing to check.'));
    }
    clear(panel, ...parts);
    if (focused) panel.querySelector('h2')?.focus();    // never drop a keyboard user out of the panel
  }

  async function refresh() {
    const mine = ++seq;
    let r;
    try {
      r = await get('/subtitle-review');
    } catch {
      if (mine !== seq) return;
      failed = true;
      if (isOpen()) fill();
      return;
    }
    if (mine !== seq) return;
    failed = false;
    items = r.items || [];
    count.textContent = items.length > 99 ? '99+' : String(items.length);
    count.hidden = !items.length;
    btn.setAttribute('aria-label', items.length ? `Subtitle checks: ${items.length} to do` : 'Subtitle checks: nothing to do');
    btn.classList.toggle('has-items', items.length > 0);
    if (isOpen()) fill();
  }

  function setOpen(open, focusButton = false) {
    panel.hidden = !open;
    btn.setAttribute('aria-expanded', String(open));
    if (open) {
      shownKey = '';
      fill();
      panel.querySelector('h2')?.focus();
      refresh();
    } else if (focusButton) {
      btn.focus();
    }
  }

  btn.addEventListener('click', () => setOpen(!isOpen()));
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen()) { e.preventDefault(); setOpen(false, true); }
  });
  document.addEventListener('click', (e) => {
    if (isOpen() && !panel.contains(e.target) && !btn.contains(e.target)) setOpen(false);
  });
  panel.addEventListener('click', (e) => { if (e.target.closest('a')) setOpen(false); });
  window.addEventListener('hashchange', () => refresh());
  window.addEventListener('lc:subtitle-review', () => refresh());
  setInterval(() => { if (document.visibilityState === 'visible') refresh(); }, 15000);
  refresh();
}
