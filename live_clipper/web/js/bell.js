// Top-bar Notifications bell: what needs a person (GET /api/attention): subtitle checks that hold a clip, posts
// that failed or could not be confirmed, destinations or the posting route that need attention, clips waiting for
// Post, and a summary when no clip matched the chosen formats. Each entry says what happened, why, and links to
// the screen where it is fixed. The list is worked out from the current state, so a fixed problem disappears; the
// count stays until then. Opening or closing the panel changes nothing.
//
// A disclosure (WAI-ARIA APG): the button toggles the panel; Escape closes it and returns focus to the button;
// it closes when focus leaves both, on a click outside, and when the pointer leaves both for a moment (never
// while the keyboard is being used in it).

import { get } from './api.js';
import { clear, fmtTime, h } from './ui.js';

// "At 12.3 s"; the original time when a trim cut that moment away, or when the clip may have been trimmed since
export const when = (f) => (f.at != null ? `At ${Number(f.at).toFixed(1)} s`
  : f.known_clock === false ? `Near ${Number(f.start).toFixed(1)} s of the clip as first cut (a trim may have moved it)`
    : `At ${Number(f.start).toFixed(1)} s of the clip as first cut (since trimmed away)`);

const GRACE_MS = 400;          // time to cross the gap between the bell and the panel

export function initBell() {
  const btn = document.getElementById('review-bell');
  const panel = document.getElementById('review-panel');
  if (!btn || !panel) return;
  const count = btn.querySelector('.bell-count');
  let items = null;          // the last list the server gave; null until the first answer
  let failed = false;
  let shownKey = '';         // what the panel shows now: unchanged answers leave it (and focus, scroll) alone
  let seq = 0;               // only the newest answer counts: a slow older one never brings back a cleared count
  let keyboard = false;      // the keyboard was used in the bell or panel since the pointer last was
  let leaveTimer = 0;

  const isOpen = () => !panel.hidden;

  function entry(it) {
    return h('li', { class: `bell-item ${it.kind || ''}` },
      h('p', { class: 'bell-type' }, it.type),
      h('p', { class: 'bell-title' }, it.subject),
      h('p', {}, it.what),
      it.why ? h('p', { class: 'small' }, it.why) : null,
      it.at ? h('p', { class: 'small muted' }, fmtTime(it.at)) : null,
      h('a', { class: 'btn small', href: it.action.link }, it.action.label));
  }

  function fill() {
    const key = JSON.stringify([items, failed]);
    if (key === shownKey && panel.childElementCount) return;
    shownKey = key;
    const focused = panel.contains(document.activeElement);
    const parts = [h('h2', { id: 'review-title', tabindex: '-1' }, 'Notifications')];
    if (failed) {
      const retry = h('button', { type: 'button', class: 'btn small', help: 'Check for notifications again.' }, 'Try again');
      retry.addEventListener('click', () => refresh());
      parts.push(h('p', { role: 'alert' }, items ? 'Could not refresh. These are the last notifications we could load.'
        : 'Could not load this list.'), retry);
    }
    if (items && items.length) {
      parts.push(h('ul', { class: 'bell-list' }, items.map(entry)));
    } else if (!failed && items) {
      parts.push(h('p', {}, 'Nothing needs your attention.'));
    } else if (!failed) {
      parts.push(h('p', { role: 'status' }, 'Checking for notifications…'));
    }
    clear(panel, ...parts);
    if (focused) panel.querySelector('h2')?.focus();    // never drop a keyboard user out of the panel
  }

  async function refresh() {
    const mine = ++seq;
    let r;
    try {
      r = await get('/attention');
    } catch {
      if (mine !== seq) return;
      failed = true;
      if (items === null) btn.setAttribute('aria-label', 'Notifications: could not load');  // never a false "nothing"
      if (isOpen()) fill();
      return;
    }
    if (mine !== seq) return;
    failed = false;
    items = r.items || [];
    count.textContent = items.length > 99 ? '99+' : String(items.length);
    count.hidden = !items.length;
    btn.setAttribute('aria-label', items.length
      ? `Notifications: ${items.length} ${items.length === 1 ? 'needs' : 'need'} attention` : 'Notifications: nothing new');
    btn.classList.toggle('has-items', items.length > 0);
    if (isOpen()) fill();
  }

  function setOpen(open, focusButton = false) {
    clearTimeout(leaveTimer);
    if (!open && panel.contains(document.activeElement)) focusButton = true;   // focus never vanishes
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
    if (btn.contains(e.target) || panel.contains(e.target)) keyboard = e.key !== 'Escape' || keyboard;
    if (e.key === 'Escape' && isOpen()) { e.preventDefault(); setOpen(false, true); }
  });
  document.addEventListener('pointerdown', () => { keyboard = false; }, true);
  document.addEventListener('click', (e) => {
    if (isOpen() && !panel.contains(e.target) && !btn.contains(e.target)) setOpen(false);
  });
  for (const el of [btn, panel]) {
    el.addEventListener('focusout', (e) => {      // focus moved somewhere outside the bell and its panel
      const to = e.relatedTarget;
      if (isOpen() && to && !panel.contains(to) && !btn.contains(to)) setOpen(false);
    });
    el.addEventListener('pointerenter', () => clearTimeout(leaveTimer));
    el.addEventListener('pointerleave', (e) => {
      if (!isOpen() || e.pointerType === 'touch' || keyboard) return;
      clearTimeout(leaveTimer);
      leaveTimer = setTimeout(() => { if (!keyboard) setOpen(false); }, GRACE_MS);
    });
  }
  panel.addEventListener('click', (e) => { if (e.target.closest('a')) setOpen(false); });
  window.addEventListener('hashchange', () => refresh());
  window.addEventListener('lc:subtitle-review', () => refresh());
  setInterval(() => { if (document.visibilityState === 'visible') refresh(); }, 15000);
  btn.disabled = false;  // the page starts with it disabled: a click before this point would do nothing
  refresh();
}
