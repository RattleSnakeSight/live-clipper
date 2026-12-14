// Dashboard: what waits on you, then monitoring (every channel's state) beside clip work (recent clips, posting).

import { get, list, post } from '../api.js';
import {
  CHANNEL_STATES, CLIP_STATES, channelName, clipName, clipStatus, clipTitle, pendingWatch, pill, platformName, runsTopicMode, statusSource, svcError,
} from '../labels.js';
import { ago, busy, h, patch, poll, sentence, titleRow, toast } from '../ui.js';

// channels that need a look come first
const ORDER = ['needs_action', 'reconnecting', 'recording', 'waiting', 'offline', 'disabled'];
const rank = (c) => (ORDER.indexOf(c.state) + 1) || ORDER.length + 1;
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function probeProblem(detail) {
  if (!detail) return '';
  if (/\b(401|403)\b|unauthori[sz]ed/i.test(detail)) return 'The platform refused access. Check the connection on Sources.';
  if (/\b429\b|too many requests/i.test(detail)) return 'The platform is limiting requests. Live Clipper will retry.';
  if (/\b404\b|channel not found/i.test(detail)) return 'The channel could not be found. Check its link.';
  if (/ProxyError|ConnectionPool|timed out|unable to open URL|name resolution|connection refused/i.test(detail))
    return 'Live Clipper could not reach the platform. Check the internet connection while it retries.';
  return '';
}

function sourceSummary(c) {
  const platform = platformName(c.platform);
  if (!c.status_source || c.state === 'disabled') return platform;
  if (c.status_source.startsWith('stream probe')) return `${platform} · Direct stream checks (slower)`;
  if (c.status_source === 'creator-provided feed') return 'Stream from the creator';
  return `Live checks through ${platform}`;
}

function channelRow(c, refresh, expanded) {
  const needs = c.state === 'needs_action';
  const rejected = needs && /credentials rejected|(?:refused|rejected) the (?:client credentials|credentials|access token)/i.test(c.detail);
  const problem = rejected ? `${platformName(c.platform)} rejected the connection.`
    : c.state !== 'disabled' && probeProblem(c.detail);
  const name = channelName(c);
  const details = h('div', { id: `source-info-${c.id}`, class: 'small meta', hidden: !expanded },
    h('p', {}, statusSource(c)), problem ? h('p', {}, c.detail) : null);
  const toggle = h('button', { type: 'button', class: 'btn small ghost', dataset: { key: `details-${c.id}` },
    'aria-expanded': String(expanded), 'aria-controls': details.id, help: `Show how the app checks ${name} and any connection error.` }, 'Details');
  toggle.addEventListener('click', () => {
    details.hidden = !details.hidden;
    toggle.setAttribute('aria-expanded', String(!details.hidden));
  });
  const armed = Boolean(c.enabled); // a channel is watched exactly while it is armed
  const arm = armed
    ? h('button', { type: 'button', class: 'btn small', dataset: { key: `arm-${c.id}` },
      help: 'Stop watching this channel. Nothing is recorded until you start it again.' }, 'Stop watching')
    : h('button', { type: 'button', class: 'btn small', dataset: { key: `arm-${c.id}` },
      help: 'Start watching this channel for its stream.' }, 'Start watching');
  arm.addEventListener('click', busy(arm, async () => {
    try {
      await post(`/channels/${c.id}/${armed ? 'disarm' : 'arm'}`);
      await refresh();
    } catch (e) { toast(e.message, true); }
  }));
  return h('article', { class: `chan${needs ? ' needs' : ''}`, 'aria-labelledby': `ch-${c.id}`, dataset: { id: c.id } },
    h('div', { class: 'chan-main' },
      h('div', { class: 'grow' }, h('div', { class: 'name', id: `ch-${c.id}` }, name),
        h('div', { class: 'meta' }, sourceSummary(c)),
        // recording whenever the channel is live is the default and needs no line
        runsTopicMode(c) ? h('div', { class: 'meta' }, 'Records only while the stream title matches its format') : null,
        c.gate_change_pending ? h('div', { class: 'small' }, pendingWatch(c)) : null,
        !needs && !problem && c.detail && c.state !== 'disabled' ? h('div', { class: 'meta' }, sentence(c.detail)) : null),
      problem && !needs ? h('span', { class: 'pill warn' }, 'Connection problem') : pill(CHANNEL_STATES, c.state),
      h('div', { class: 'row' }, arm,
        h('a', { class: 'btn small ghost', href: `#/channels/${c.id}`, dataset: { key: `edit-${c.id}` },
          help: `Change the settings for ${name}.` }, 'Edit'), toggle)),
    details,
    needs || problem ? h('div', { class: 'note', role: 'status' },
      h('p', {}, problem || c.detail || 'This channel needs your attention.'),
      c.fix ? h('p', { class: 'small' }, c.fix) : null,
      c.fix_link ? h('a', { class: 'act', href: c.fix_link, dataset: { key: `fix-${c.id}` },
        help: 'Open the screen where this can be fixed.' }, 'Fix this') : null) : null);
}

function finding(channels) {
  const by = (s) => channels.filter((c) => c.state === s).length;
  const parts = [];
  if (by('needs_action')) parts.push(`${by('needs_action')} need${by('needs_action') > 1 ? '' : 's'} action`);
  if (by('recording')) parts.push(`${by('recording')} recording`);
  if (by('reconnecting')) parts.push(`${by('reconnecting')} reconnecting`);
  if (by('waiting')) parts.push(`${by('waiting')} waiting`);
  if (by('offline')) parts.push(`${by('offline')} offline`);
  if (by('disabled')) parts.push(`${by('disabled')} disabled`);
  if (!channels.length) return 'No channels yet. Add one to start clipping.';
  return [plural(channels.length, 'channel'), ...parts].map((s) => s.replaceAll(' ', '\u00a0')).join(' · ');
}

const head = (id, title, link) => h('div', { class: 'group-head' }, h('h2', { id }, title), link || null);

export async function render(main) {
  const sub = h('p', { class: 'finding', role: 'status' });
  const attention = h('section', { id: 'attention', class: 'group attention', 'aria-labelledby': 'at-title', hidden: true });
  const rows = h('div', { class: 'group', id: 'channel-cards' });
  const clipsBox = h('div', { class: 'group' });
  const postBox = h('div', { class: 'group' });
  const healthBox = h('div', { class: 'group' });
  const add = h('a', { class: 'btn primary', href: '#/channels/new', help: 'Paste a streamer link to start watching a channel.' }, 'Add channel');
  main.append(
    titleRow('Dashboard', sub, add),
    attention,
    h('div', { class: 'grid-main' },
      h('div', {},
        h('section', { 'aria-labelledby': 'ch-title' }, head('ch-title', 'Channels'), rows),
        h('section', { 'aria-labelledby': 'hl-title' },
          head('hl-title', 'App status', h('a', { class: 'end small act', href: '#/status', help: 'Open the Status page for details and logs.' }, 'Details')),
          healthBox)),
      h('aside', { id: 'rail', 'aria-label': 'Clips and posting' },
        h('section', { 'aria-labelledby': 'rc-title' },
          head('rc-title', 'Recent clips', h('a', { class: 'end small act', href: '#/clips', help: 'Open the full clip library.' }, 'View all')),
          clipsBox),
        h('section', { 'aria-labelledby': 'ps-title' }, head('ps-title', 'Posting, last 24 hours'), postBox))));

  // what waits on the user, gathered from the loads below: clips to post, failed posts, parts that did not start
  const todo = { held: 0, failed: [], bad: 0 };
  function drawAttention() {
    const items = [];
    if (todo.held) {
      items.push(h('li', {}, h('div', { class: 'grow title' }, `${plural(todo.held, 'clip')} waiting for you to post`),
        h('a', { class: 'btn primary', href: '#/clips', dataset: { key: 'todo-held' }, help: 'Open the review queue to post waiting clips.' }, 'Review clips')));
    }
    if (todo.failed.length) {
      items.push(h('li', {}, h('div', { class: 'grow title' }, `${plural(todo.failed.length, 'post')} failed in the last 24 hours`),
        h('a', { class: 'btn', href: `#/clips/${todo.failed[0].clip_id}`, dataset: { key: 'todo-failed' },
          help: 'Open the clip whose post failed to see the error and try again.' }, 'See what failed')));
    }
    if (todo.bad) {
      items.push(h('li', {}, h('div', { class: 'grow title' }, `${plural(todo.bad, 'part')} of the app failed to start`),
        h('a', { class: 'btn', href: '#/status', dataset: { key: 'todo-bad' }, help: 'Open the Status page to see which part failed.' }, 'Open status')));
    }
    attention.hidden = !items.length;
    add.classList.toggle('primary', !todo.held);
    patch(attention, [h('h2', { id: 'at-title', class: 'sr-only' }, 'Waiting on you'), h('ul', { class: 'rows' }, items)]);
  }

  let names = {};
  let lastChannels = '';
  async function loadChannels() {
    const channels = list(await get('/channels'), 'channels').sort((a, b) => rank(a) - rank(b));
    const key = JSON.stringify(channels);
    if (key === lastChannels) return;
    lastChannels = key;
    const expanded = new Set([...rows.querySelectorAll('[aria-expanded=true]')].map((b) => b.closest('article').dataset.id));
    names = Object.fromEntries(channels.map((c) => [c.id, channelName(c)]));
    sub.textContent = finding(channels);
    patch(rows, channels.length ? channels.map((c) => channelRow(c, loadChannels, expanded.has(String(c.id))))
      : h('div', { class: 'empty' }, h('strong', {}, 'No channels yet'),
        'Add a Twitch, Kick or YouTube channel and the app starts watching for its stream. ',
        h('a', { href: '#/channels/new', help: 'Paste a streamer link to start watching a channel.' }, 'Add your first channel')));
  }

  async function loadHealth() {
    const s = await get('/status').catch(() => null);
    if (!s) {
      patch(healthBox, h('p', { class: 'muted' }, 'Cannot check the app right now. Retrying automatically.'));
      return;
    }
    const bad = Object.entries(s.services || {}).filter(([, v]) => svcError(v));
    todo.bad = bad.length;
    drawAttention();
    patch(healthBox, h('div', {},
      h('p', {}, bad.length ? `${plural(bad.length, 'part')} of the app failed to start.` : 'All parts of the app are running.'),
      h('p', { class: 'small muted num' }, `Version ${s.version} · running for ${Math.round((s.uptime || 0) / 60)} min`),
      bad.length ? h('ul', { class: 'small' }, bad.map(([n, v]) => h('li', {}, `${n}: ${svcError(v)}`))) : null));
  }

  async function loadClips() {
    const [clips, dels] = await Promise.all([
      get('/clips?limit=5').then((d) => list(d, 'clips')).catch(() => null),
      get('/publish/deliveries').then((d) => list(d, 'deliveries')).catch(() => null)]);
    patch(clipsBox, clips === null ? h('p', { class: 'muted' }, 'Clips are not available yet.')
      : clips.length ? h('ul', { class: 'rows' }, clips.slice(0, 5).map((c) => h('li', {},
        h('div', { class: 'grow' }, h('a', { class: 'rowlink', href: `#/clips/${c.id}`, dataset: { key: `recent-${c.id}` },
          help: 'Open this clip to preview, edit or post it.' }, clipName(c, names[c.channel_id])),
        h('div', { class: 'small muted' }, `${clipTitle(c)} · ${ago(c.created_at)}`)),
        pill(CLIP_STATES, clipStatus(c)))))
        : h('p', { class: 'muted' }, 'No clips yet. They appear here a minute or two after a moment is found.'));
    if (dels === null) {
      todo.held = 0;
      todo.failed = [];
      drawAttention();
      patch(postBox, h('p', { class: 'muted' }, 'Posting is not available yet.'));
      return;
    }
    const day = Date.now() / 1000 - 86400;
    const recent = dels.filter((d) => (d.created_at || 0) >= day && !d.test);
    const count = (...s) => recent.filter((d) => s.includes(d.status)).length;
    const held = dels.filter((d) => d.status === 'held');
    todo.held = new Set(held.map((d) => d.clip_id)).size;
    todo.failed = recent.filter((d) => d.status === 'failed');
    drawAttention();
    const stat = (label, n) => h('div', {}, h('dt', {}, label), h('dd', {}, String(n)));
    const tests = held.filter((d) => d.test).length;
    patch(postBox, [
      h('dl', { class: 'stat' },
        stat('Posted', count('published', 'private', 'draft')),
        stat('In progress', count('queued', 'uploading', 'processing', 'waiting_language', 'uncertain')),
        stat('Failed', count('failed'))),
      h('p', { class: 'small muted' }, 'The totals above count each destination separately and exclude test posts.'),
      held.length ? h('p', { class: 'small' }, h('strong', {}, `${plural(held.length, 'post')} waiting`),
        ` across ${plural(todo.held, 'clip')} right now`, tests ? `, including ${plural(tests, 'test post')}.` : '.') : null]);
  }

  await loadChannels();
  await Promise.all([loadHealth(), loadClips()]);
  const stops = [poll(loadChannels, 4000), poll(loadHealth, 4000), poll(loadClips, 15000)];
  return () => stops.forEach((s) => s());
}
