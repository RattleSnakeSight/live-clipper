// Boot, hash router, health badge and first-run flow (wizard, then the guided tour).

import { appState, get, setLockedHandler, setUnauthorizedHandler } from './api.js';
import { clear, h, initHelp } from './ui.js';
import { svcError } from './labels.js';
import { maybeStartTour } from './tour.js';
import { initBell } from './bell.js';
import { syncTheme } from './theme.js';
import { checkOnOpen, gateShown, hideGate, isGated, showGate } from './update.js';
import * as dashboard from './views/dashboard.js';
import * as channels from './views/channels.js';
import * as sources from './views/sources.js';
import * as clips from './views/clips.js';
import * as formats from './views/formats.js';
import * as presets from './views/presets.js';
import * as destinations from './views/destinations.js';
import * as settings from './views/settings.js';
import * as status from './views/status.js';
import * as guide from './views/guide.js';
import * as wizard from './views/wizard.js';

export const ROUTES = { dashboard, channels, sources, clips, formats, presets, destinations, settings, status, guide, setup: wizard };
const TITLES = {
  dashboard: 'Dashboard', channels: 'Channels', sources: 'Sources', clips: 'Clips', formats: 'Formats and rules',
  presets: 'Presets', destinations: 'Destinations', settings: 'Settings', status: 'Status', guide: 'Help', setup: 'Setup',
};

const main = document.getElementById('main');
const sidebar = document.getElementById('sidebar');
const menu = document.getElementById('menu-btn');
let cleanup = null;
let activeHash = null;
let renderSeq = 0;
let setupDone = false;
let signedOut = false;

export function parseHash() {
  const parts = (location.hash.replace(/^#\/?/, '') || 'dashboard').split('/').map(decodeURIComponent);
  return { route: parts[0], params: parts.slice(1) };
}

export function navigate(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

export function markSetupDone() { setupDone = true; }

function setMenu(open) {
  sidebar.classList.toggle('open', open);
  menu.setAttribute('aria-expanded', String(open));
  if (open) (sidebar.querySelector('[aria-current="page"]') || sidebar.querySelector('a')).focus();
}

function initNavigation() {
  // The hash belongs to the router. Skipping navigation must never leave an edited form.
  document.querySelector('.skip').addEventListener('click', (e) => {
    e.preventDefault();
    setMenu(false);
    main.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  });
  menu.addEventListener('click', () => setMenu(!sidebar.classList.contains('open')));
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && sidebar.classList.contains('open')) {
      setMenu(false);
      menu.focus();
    }
  });
  document.addEventListener('focusin', (e) => {
    if (sidebar.classList.contains('open') && !sidebar.contains(e.target) && e.target !== menu) setMenu(false);
  });
  // A link to the current page does not fire hashchange.
  document.addEventListener('click', (e) => {
    const link = e.target.closest('a[href]');
    if (sidebar.classList.contains('open') && link && link.hash === location.hash) {
      setMenu(false);
      main.focus({ preventScroll: true });
    }
  });
  matchMedia('(max-width: 760px)').addEventListener('change', () => setMenu(false));
}

async function render() {
  if (signedOut || gateShown()) return;
  let { route, params } = parseHash();
  if (!setupDone && route !== 'setup') {
    location.replace('#/setup');
    return;
  }
  if (!ROUTES[route]) { route = 'dashboard'; params = []; }
  if (cleanup?.canLeave && !cleanup.canLeave()) {
    history.replaceState(null, '', activeHash);
    return;
  }
  activeHash = location.hash || '#/dashboard';
  const top = history.state?.y || 0;            // Back returns to where the page was left; a new page starts at its top
  if (cleanup) { cleanup(); cleanup = null; }
  document.body.classList.toggle('setup-mode', route === 'setup');
  setMenu(false);
  for (const a of document.querySelectorAll('a[data-route]')) { // the sidebar and the phone tab bar
    if (a.dataset.route === route) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  document.title = `${TITLES[route]} - Live Clipper`;
  // each render gets its own container, so a slow earlier render cannot write into the new page
  const view = h('div', { class: 'view' });
  clear(main, view);
  const seq = ++renderSeq;
  const focusBefore = document.activeElement;   // to see, when the page is ready, whether the user moved on meanwhile
  try {
    const done = (await ROUTES[route].render(view, params)) || null;
    if (seq !== renderSeq) { if (done) done(); return; }
    cleanup = done;
  } catch (e) {
    if (signedOut || gateShown() || seq !== renderSeq) return;
    clear(view, h('div', { class: 'title-row' }, h('div', {}, h('h1', {}, TITLES[route]))),
      h('p', { class: 'note bad', role: 'alert' }, `This page could not load: ${e.message}`),
      h('p', { class: 'small muted' }, 'Check the Status page, or reload this tab.'));
  }
  if (gateShown()) return; // a request was refused for the update: the gate screen has the focus
  // A page can finish loading after the user has started on it (typing in a field that was already there, moving
  // to a link). Then the focus and the scroll position are theirs: only an untouched page is scrolled.
  const at = document.activeElement;
  const untouched = !at || at === document.body || at === focusBefore;
  if (untouched && !document.querySelector('.tour-layer')) { // the tour keeps focus in its own dialog
    window.scrollTo(0, top);
    main.focus({ preventScroll: true });
  }
  document.dispatchEvent(new CustomEvent('view:rendered', { detail: route }));
}

async function updateHealth() {
  const badge = document.getElementById('health-badge');
  const set = (tone, text, help) => {
    if (badge.textContent === text) return;     // a live region: writing the same words again could be read out again
    badge.className = `pill ${tone}`;
    badge.textContent = text;
    badge.dataset.help = help;
  };
  try {
    const s = await get('/status');
    if (isGated(s.update)) { showGate(s.update); return; }
    const errors = Object.entries(s.services || {}).filter(([, v]) => svcError(v));
    if (errors.length) set('warn', `${errors.length} app problem${errors.length > 1 ? 's' : ''}`, 'Open Status to see which part failed.');
    else set('pos', 'Running', 'All parts of the app are running.');
  } catch {
    set('neg', 'Not reachable', 'Live Clipper did not answer. Checking again automatically.');
  }
}

function showSignedOut() {
  signedOut = true;
  document.body.classList.add('setup-mode');
  clear(main, h('div', { class: 'wizard' },
    h('h1', {}, 'Open Live Clipper from its own link'),
    h('p', { class: 'help' }, 'This tab is not signed in. Run "live-clipper start" again: it opens a signed-in tab. '
      + 'The sign-in link only works on this computer.')));
}

async function boot() {
  initHelp();
  syncTheme();
  setUnauthorizedHandler(() => { if (!signedOut) showSignedOut(); });
  setLockedHandler((u) => { if (!signedOut) showGate(u); });
  initNavigation();
  // every open checks for an update first; the app runs only when this copy is current
  const slow = setTimeout(() => { if (!gateShown()) showGate({ state: 'checking' }); }, 400);
  const update = await checkOnOpen();
  clearTimeout(slow);
  if (signedOut) return;
  if (isGated(update)) { showGate(update); return; }
  if (gateShown()) hideGate();
  initBell(); // as soon as the app may make requests: the bell is on screen (disabled until it can answer)
  try {
    setupDone = (await appState('setup.completed')) === true;
  } catch {
    if (signedOut || gateShown()) return;
  }
  history.scrollRestoration = 'manual';
  window.addEventListener('scrollend', () => { // right after Back the address is already the next page's: not its place
    if ((location.hash || '#/dashboard') === activeHash) history.replaceState({ y: scrollY }, '');
  });
  window.addEventListener('hashchange', render);
  await render();
  if (gateShown()) return;
  updateHealth();
  setInterval(() => { if (document.visibilityState === 'visible' && !signedOut) updateHealth(); }, 5000);
  if (setupDone) maybeStartTour();
  watchNotifications();
}

// Shows new app notifications as browser notifications while this tab is open (if the user allowed them).
async function watchNotifications() {
  let since = null;
  const tick = async () => {
    if (signedOut) return;
    try {
      const r = await get(`/notifications?since=${since ?? 0}`);
      // only when the notification setting includes the browser
      const method = since === null || !(r.items || []).length ? null
        : ((await get('/setup/state')).answers || {})['notify.method'] || 'browser';
      if (['browser', 'both'].includes(method) && 'Notification' in window && Notification.permission === 'granted') {
        for (const n of r.items || []) new Notification(n.title, { body: n.body, tag: `lc-${n.id}` });
      }
      since = r.latest ?? since ?? 0;
    } catch { /* notifications service not available */ }
  };
  await tick();
  setInterval(tick, 15000);
}

boot();
