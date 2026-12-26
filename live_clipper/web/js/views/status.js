// Status: health of each part of the app, restarts, disk and recent log lines (already redacted by the server).

import { get } from '../api.js';
import { svcError } from '../labels.js';
import { fmtBytes, fmtDuration, fmtTime, h, patch, poll, titleRow } from '../ui.js';

export async function render(main) {
  const box = h('div', { id: 'status-main', class: 'stack' });
  const refresh = h('button', { type: 'button', class: 'btn', help: 'Load the latest status and log lines.' }, 'Refresh');
  const error = h('p', { role: 'alert', class: 'note bad', hidden: true });
  main.append(titleRow('Status', 'Check what is running, recent restarts and the latest logs. Secrets are hidden.', refresh), error, box);

  let turn = 0;
  const slots = [];                              // one per section, so only a section that changed is drawn again
  async function load() {
    const mine = ++turn;
    const d = await get('/diagnostics').catch(() => null);
    if (mine !== turn) return;
    error.hidden = Boolean(d);
    if (!d) {
      error.textContent = box.childElementCount ? 'Could not refresh. The last status is shown below. Choose Refresh to try again.'
        : 'Could not load the app status. Choose Refresh to try again.';
      return;
    }
    const services = Object.entries(d.services || {});
    const bad = services.filter(([, v]) => svcError(v));
    const tool = (t) => (t && t.found ? `Found${t.version ? ` (${t.version})` : ''}` : 'Not found');
    const sections = [
      h('section', { class: 'panel', 'aria-labelledby': 'st-health' },
        h('h2', { id: 'st-health' }, bad.length ? `${bad.length} ${bad.length === 1 ? 'part needs' : 'parts need'} attention` : 'Everything is running'),
        h('dl', { class: 'kv', style: 'margin-top: 8px' },
          h('dt', {}, 'Version'), h('dd', {}, d.version || '-'),
          h('dt', {}, 'Running for'), h('dd', {}, fmtDuration(d.uptime)),
          h('dt', {}, 'Free disk'), h('dd', {}, d.disk ? `${fmtBytes(d.disk.free_bytes)} of ${fmtBytes(d.disk.total_bytes)}` : '-'),
          h('dt', {}, 'FFmpeg'), h('dd', {}, tool(d.ffmpeg)),
          h('dt', {}, 'FFprobe'), h('dd', {}, tool(d.ffprobe)))),
      h('section', { class: 'panel', 'aria-labelledby': 'st-svc' }, h('h2', { id: 'st-svc' }, 'Parts of the app'),
        services.length ? h('div', { class: 'table-wrap' }, h('table', {},
          h('thead', {}, h('tr', {}, h('th', { scope: 'col' }, 'Part'), h('th', { scope: 'col' }, 'State'), h('th', { scope: 'col' }, 'Details'))),
          h('tbody', {}, services.map(([name, v]) => h('tr', {}, h('td', {}, name),
            h('td', {}, h('span', { class: `pill ${svcError(v) ? 'neg' : 'pos'}` }, svcError(v) ? 'Failed' : 'Running')),
            h('td', { class: 'small' }, svcError(v) || summarize(v)))))))
          : h('p', { class: 'muted' }, 'No parts reported yet.')),
      h('section', { class: 'panel', 'aria-labelledby': 'st-rs' }, h('h2', { id: 'st-rs' }, 'Restarts'),
        h('p', {}, d.restarts && d.restarts.count ? `The app restarted itself ${d.restarts.count} time${d.restarts.count > 1 ? 's' : ''} after a problem.` : 'No restarts.'),
        d.restarts && d.restarts.recent && d.restarts.recent.length ? h('ul', { class: 'small' },
          d.restarts.recent.slice(0, 10).map((r) => h('li', {}, `${fmtTime(r.ts)}: ${r.message}`))) : null),
      h('section', { class: 'panel', 'aria-labelledby': 'st-log' }, h('h2', { id: 'st-log' }, 'Recent log lines'),
        h('p', { class: 'small muted', style: 'margin-bottom: 8px' }, 'Tokens and passwords are replaced with [redacted] before they reach this page.'),
        (d.log_tail || []).length ? h('pre', { class: 'log', tabindex: 0, 'aria-label': 'Recent log lines' }, d.log_tail.join('\n'))
          : h('p', { class: 'muted' }, 'The log is empty.'))];
    if (!slots.length) {
      slots.push(...sections.map(() => h('div')));
      box.append(...slots);
    }
    sections.forEach((s, i) => patch(slots[i], s));
  }
  refresh.addEventListener('click', () => load());
  await load();
  return poll(load, 10000);
}

function summarize(v) {
  if (!v || typeof v !== 'object') return String(v ?? '');
  return Object.entries(v).filter(([, x]) => x === null || typeof x !== 'object')
    .map(([k, x]) => `${k.replace(/_/g, ' ')}: ${x}`).join(' · ');
}
