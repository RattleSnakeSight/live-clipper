// Clips: review queue, library with filters, and the per-clip editor (GET /api/clips, /api/clips/{id},
// POST /api/clips/{id}/render|review|publish, /api/publish/*).

import { ApiError, get, list, post } from '../api.js';
import { CLIP_STATES, DELIVERY_STATES, channelName, clipName, clipStatus, clipTitle, pill } from '../labels.js';
import { ago, busy, confirmDialog, fmtDuration, fmtTime, h, inputDialog, poll, patch, selectField, switchField, textField, titleRow, toast } from '../ui.js';
import { schemaHelp } from './docs.js';
import { when } from '../bell.js';

const LANG_NAMES = { en: 'English', es: 'Spanish' };
const PAGE = 500;                                 // the most clips GET /api/clips returns at once
const LAYOUTS = [['', 'Keep the current framing'], ['auto', 'Auto (facecam above gameplay when found)'], ['fit', 'Fit the whole frame'],
  ['crop', 'Crop the centre'], ['stack', 'Stack'], ['split', 'Split (needs facecam coordinates)'],
  ['talk', 'Just Chatting (speakers, reactions and chessboards)']];
const duration = (c) => (c.files || {}).duration;
const langOf = (c) => c.source_lang || Object.keys((c.files || {}).final || {})[0] || 'en';
// the test destination's own label repeats that nothing is posted; the button's help line says it
const destName = (d) => (d.test ? 'Test destination' : d.destination_label || d.destination);

export async function render(main, params) {
  if (params[0]) return renderClip(main, params[0]);
  const queue = h('section', { id: 'review-queue', class: 'panel', 'aria-labelledby': 'rq-title' });
  const results = h('div');
  const [channels, mode] = await Promise.all([
    get('/channels').then((d) => list(d, 'channels')).catch(() => []),
    get('/publish/mode').then((d) => d.mode).catch(() => null)]);
  const names = Object.fromEntries(channels.map((c) => [c.id, channelName(c)]));
  const ch = selectField({ label: 'Channel', help: 'Show clips from one channel only.', value: '',
    options: [{ value: '', label: 'All channels' }, ...channels.map((c) => ({ value: c.id, label: channelName(c) }))] });
  const st = selectField({ label: 'Status', help: 'Show clips in one state only.', value: '',
    options: [{ value: '', label: 'Any status' }, ...Object.entries(CLIP_STATES).filter(([v]) => v !== 'expired').map(([v, [l]]) => ({ value: v, label: l }))] });
  const q = textField({ label: 'Name or title contains', type: 'search', help: 'Show clips whose name (streamer, category, number) or title contains these words.' });
  const apply = h('button', { type: 'submit', class: 'btn', help: 'Apply the filters to the list below.' }, 'Filter');
  const filters = h('form', { class: 'inline-fields filters', role: 'search', 'aria-label': 'Filter clips' },
    ch.el, st.el, q.el, h('div', {}, apply));
  filters.addEventListener('submit', (e) => { e.preventDefault(); loadLibrary(); });
  ch.input.addEventListener('change', () => loadLibrary());
  st.input.addEventListener('change', () => loadLibrary());

  main.append(titleRow('Clips', 'Every clip the app made. Open one to preview, fix or post it.'),
    queue,
    h('section', { id: 'clip-library', class: 'panel', 'aria-labelledby': 'lib-title' },
      h('h2', { id: 'lib-title' }, 'Library'), filters, results));

  let queueTurn = 0;                              // as on the clip page: only the latest look is drawn
  let libraryTurn = 0;
  async function loadQueue() {
    const mine = ++queueTurn;
    const [held, clips] = await Promise.all([
      get('/publish/deliveries?status=held').then((d) => list(d, 'deliveries')).catch(() => null),
      get('/clips?limit=200').then((d) => list(d, 'clips')).catch(() => null)]);
    if (mine !== queueTurn) return;
    const header = h('header', {}, h('h2', { id: 'rq-title' }, 'Waiting for your approval'),
      h('a', { class: 'end small act', href: '#/destinations', dataset: { key: 'mode' },
        help: 'Switch between automatic and manual posting.' }, 'Change posting mode'));
    if (!held || !clips) {
      const retry = h('button', { type: 'button', class: 'btn small', dataset: { key: 'retry' },
        help: 'Check for clips waiting for approval again.' }, 'Try again');
      retry.addEventListener('click', busy(retry, loadQueue));
      patch(queue, [header, h('div', { class: 'row' },
        h('p', { role: 'alert' }, 'Could not load the review queue. Some clips may be waiting.'), retry)]);
      return;
    }
    const byId = Object.fromEntries(clips.map((c) => [c.id, c]));
    const entries = new Map();
    for (const d of held) {
      if (byId[d.clip_id]?.trigger?.review?.gameplay?.state === 'rejected') continue;
      if (!entries.has(d.clip_id)) entries.set(d.clip_id, []);
      entries.get(d.clip_id).push(d);
    }
    for (const c of clips) if (clipStatus(c) === 'held' && !entries.has(c.id)) entries.set(c.id, []);
    const label = (id) => (byId[id] ? clipName(byId[id], names[byId[id].channel_id]) : `Clip #${id}`);
    const meta = (c) => (c ? [clipTitle(c), ago(c.created_at), fmtDuration(duration(c))].filter(Boolean).join(' · ') : '');
    patch(queue, [
      header,
      h('p', { class: 'small muted', style: 'margin-bottom: 8px' }, mode === 'manual'
        ? 'Manual posting: every finished clip waits here until you press Post.'
        : mode === 'auto' ? 'Posting is automatic. Only clips held by a rule or the gameplay check wait here.' : 'Posting is not available yet.'),
      entries.size === 0 ? h('p', { class: 'muted' }, 'Nothing is waiting.')
        : h('ul', { class: 'rows' }, [...entries].map(([clipId, ds]) => h('li', {},
          h('div', { class: 'grow' }, h('a', { class: 'rowlink', href: `#/clips/${clipId}`, dataset: { key: `review-${clipId}` },
            help: 'Open this clip to preview or edit it before posting.' }, label(clipId)),
            h('div', { class: 'small muted' }, ds.length ? meta(byId[clipId]) : 'Held for review. Open it to approve or post it anyway.'),
            ds.some((d) => d.test) ? h('p', { class: 'small' }, 'Test destination does not publish.') : null),
          ds.length ? h('div', { class: 'row' }, ds.map((d) => postButton(d, loadQueue))) : null)))]);
  }

  let shown = null;                               // what the library shows now, so a poll redraws only on a change
  async function loadLibrary() {
    const qs = new URLSearchParams({ limit: '200' });
    if (ch.input.value) qs.set('channel_id', ch.input.value);
    const mine = ++libraryTurn;
    const words = q.input.value.trim().toLowerCase();
    // Browsing shows the newest clips. A search or a state filter looks through every clip that still has its
    // files, a page of the API at a time, so a match is not missed because it is older than the first page.
    const all = Boolean(words || st.input.value);
    let rows = [];
    for (let offset = 0; ; offset += PAGE) {
      if (all) { qs.set('limit', String(PAGE)); qs.set('offset', String(offset)); }
      const page = await get(`/clips?${qs}`).then((d) => list(d, 'clips')).catch(() => null);
      if (mine !== libraryTurn) return;
      if (!page) {
        shown = null;
        patch(results, h('p', { class: 'note', role: 'alert' }, 'Could not load the library. Choose Filter to try again.'));
        return;
      }
      rows = rows.concat(page);
      if (!all || page.length < PAGE) break;
    }
    if (st.input.value) rows = rows.filter((c) => clipStatus(c) === st.input.value);
    const named = (c) => clipName(c, names[c.channel_id]);
    if (words) rows = rows.filter((c) => `${named(c)} ${clipTitle(c)}`.toLowerCase().includes(words));
    const filtered = Boolean(ch.input.value || st.input.value || words);
    const now = JSON.stringify([filtered, rows.map((c) => [c.id, clipStatus(c), named(c), clipTitle(c), duration(c),
      c.posting?.summary])]);
    if (now === shown) return;
    shown = now;
    patch(results, rows.length ? h('div', { class: 'table-wrap' }, h('table', {},
      // on a phone the three middle columns move under the title, so the title and the status both fit
      h('thead', {}, h('tr', {}, ['Clip', 'Channel', 'Made', 'Length', 'Status'].map((t, i) => h('th',
        { scope: 'col', class: [i === 3 ? 'n' : '', i > 0 && i < 4 ? 'sm-hide' : ''].join(' ').trim() || null }, t)))),
      h('tbody', {}, rows.map((c) => h('tr', {},
        h('td', {}, h('a', { class: 'rowlink', href: `#/clips/${c.id}`, dataset: { key: `clip-${c.id}` }, help: 'Open this clip to preview, edit or post it.' }, named(c)),
          h('div', { class: 'small muted' }, clipTitle(c)),
          h('div', { class: 'sm-only small muted' }, [c.channel_name || names[c.channel_id], ago(c.created_at), fmtDuration(duration(c))].filter(Boolean).join(' · '))),
        h('td', { class: 'sm-hide' }, c.channel_name || names[c.channel_id] || '-'), h('td', { class: 'sm-hide' }, ago(c.created_at)),
        h('td', { class: 'n sm-hide' }, fmtDuration(duration(c))),
        h('td', {}, pill(CLIP_STATES, clipStatus(c)),
          c.posting ? h('div', { class: 'small muted posting-line' }, c.posting.summary) : null))))))
      : h('p', { class: 'muted' }, filtered ? 'No clips match these filters.' : 'No clips yet. They appear a minute or two after a moment is found.'));
  }

  await Promise.all([loadQueue(), loadLibrary()]);
  // the library too: a cleanup can remove a clip while this page stands open
  return poll(async () => { await loadQueue(); await loadLibrary(); }, 8000);
}

// What "Post anyway" actually did: new deliveries, or the ones that already had this clip and why they wait.
// Only what this app's own delivery rows show: posting done elsewhere (a separate sender) is not visible here.
export function postResult(added, all) {
  const line = (d) => {
    const [label, , desc] = DELIVERY_STATES[d.status] || [d.status];
    const last = (d.history || []).at(-1);
    return `${destName(d)}: ${label}${last && last.detail ? ` (${last.detail})` : desc ? ` (${desc})` : ''}`;
  };
  if (added.length) return `Added to posting. ${added.map(line).join('; ')}.`;
  if (!all.length) return 'No destination in this app took this clip.';
  return `Nothing new was added: this clip is already in posting. ${all.map(line).join('; ')}.`;
}

function actionButton(label, help, key, fn, cls = 'btn small') {
  const b = h('button', { type: 'button', class: cls, dataset: { key }, help }, label);
  b.addEventListener('click', busy(b, async () => { try { await fn(); } catch (e) { toast(e.message, true); } }));
  return b;
}

function postButton(d, refresh) {
  return actionButton(`Post to ${destName(d)}`,
    d.test ? 'Send it to the test destination. Nothing is posted anywhere.' : `Post this clip to ${destName(d)} now.`,
    `post-${d.id}`, async () => {
      const r = await post(`/publish/deliveries/${d.id}/post`);
      toast(r.url ? `Posted: ${r.url}` : 'Sent for posting.');
      await refresh();
    }, d.test ? 'btn small' : 'btn small primary');
}

// buttons for one delivery row, by state
function deliveryActions(d, refresh, rejected = false) {
  const act = (label, help, path, body, msg) => actionButton(label, help, `${path}-${d.id}`, async () => {
    const result = await post(`/publish/deliveries/${d.id}/${path}`, body);
    toast(result.status === 'held' ? 'Waiting for you to press Post.' : msg);
    await refresh();
  });
  const out = [];
  if (!rejected && d.status === 'held') out.push(postButton(d, refresh));
  if (!rejected && ['failed', 'cancelled', 'paused'].includes(d.status)) out.push(act('Retry', 'Try posting this clip to this destination again.', 'retry', {}, 'Queued again.'));
  if (d.status === 'uncertain') out.push(act('Check again', 'Ask the site again whether the upload landed.', 'recheck', {}, 'Checked.'));
  if (d.status === 'needs_confirmation') {
    out.push(actionButton('Confirm posted', 'You checked the account and the clip is there. Nothing is uploaded again. You can add the post address.',
      `confirm-posted-${d.id}`, async () => {
        const done = await inputDialog({ title: 'Mark as posted?', ok: 'Mark as posted',
          body: 'Only confirm after checking the account: the clip is there. Nothing is uploaded again.',
          label: 'Post address (optional)', help: 'Paste the link to the post so you can open it from this page later. Leave it empty if you do not have it.',
          submit: (url) => post(`/publish/deliveries/${d.id}/confirm-posted`, url ? { url } : {}) });
        if (done) { toast('Marked as posted.'); await refresh(); }
      }));
    out.push(actionButton('Confirm not posted', 'You checked the account and the clip is not there. The app uploads it again.',
      `confirm-not-posted-${d.id}`, async () => {
        if (!await confirmDialog({ title: 'Upload it again?', body: 'Only confirm after checking the account: the clip is uploaded again.', ok: 'Upload again' })) return;
        const result = await post(`/publish/deliveries/${d.id}/confirm-not-posted`, { confirm: true });
        toast(result.status === 'cancelled' ? 'Cancelled.' : result.status === 'held' ? 'Waiting for you to press Post.' : 'Queued again.');
        await refresh();
      }));
  }
  if (!rejected && ['held', 'queued', 'waiting_language', 'paused', 'blocked'].includes(d.status)) {
    out.push(act('Cancel', 'Do not post this clip to this destination.', 'cancel', {}, 'Cancelled.'));
  }
  return out;
}

// Subtitles the second listen could not confirm: what was found, what to do, and the explicit check. Opening the
// page changes nothing; the check names the version shown here, so a changed clip must be looked at again.
// A talking clip's video whose layout needs a person (another person's video, an overlay, people around the
// board...): it is posted by no route until someone looks at that exact video and marks it as checked
// (POST /api/clips/{id}/talk-review/checked). A new render asks again.
function talkCheck(clip) {
  const langs = Object.entries(clip.talk_review || {});
  if (!langs.length) return null;
  // the finished video of that language (the version the check is for), not the preview
  const play = (at, lang) => {
    const v = document.querySelector('#clip-editor .stage video');
    const url = (clip.media?.final || {})[lang];
    if (!v || !url) return;
    const go = () => { v.currentTime = Math.max(0, at); v.play().catch(() => {}); };
    if (!v.src.endsWith(url)) {
      v.hidden = false;
      v.src = url;
      v.addEventListener('loadedmetadata', go, { once: true });
    } else go();
  };
  const open = langs.filter(([, r]) => r.pending);
  if (!open.length) return h('p', { class: 'note' }, 'Video marked as checked. The usual posting rules apply.');
  const out = h('p', { class: 'small', role: 'status' });
  const blocks = open.map(([lang, r]) => {
    const button = h('button', { type: 'button', class: 'btn', help: 'Say that you watched this video. It then goes through the usual posting rules; this button posts nothing itself.' },
      langs.length > 1 ? `Mark as checked (${LANG_NAMES[lang] || lang})` : 'Mark as checked');
    button.addEventListener('click', busy(button, async () => {
      out.textContent = '';
      try {
        await post(`/clips/${clip.id}/talk-review/checked`, { lang, token: r.token });
        toast('Video marked as checked.');
        window.dispatchEvent(new HashChangeEvent('hashchange'));
      } catch (e) {
        out.textContent = e instanceof ApiError ? e.message : String(e);
      }
    }));
    return [h('ul', {}, r.parts.map((p) => h('li', {}, `${Number(p.start).toFixed(1)}–${Number(p.end).toFixed(1)} s: ${(p.flags || []).join('; ')}. `,
      h('button', { type: 'button', class: 'btn small ghost', help: 'Play the clip from the start of this part.', onclick: () => play(Number(p.start), lang) },
        `Play from ${Number(p.start).toFixed(1)} s`)))), button];
  });
  return h('section', { class: 'panel', id: 'talk-check', 'aria-labelledby': 'tc-title' },
    h('h2', { id: 'tc-title' }, 'Video to check before posting'),
    h('p', {}, 'Part of this video needs a person to look before it is posted, for example because it shows another '
      + 'person\'s video. This clip is not posted, by any route, until you check it.'),
    blocks,
    h('p', { class: 'small' }, 'After the check the usual posting rules apply: with Automatic posting it may be posted; '
      + 'anything already waiting for you still needs Post. A new render of this clip asks again.'),
    out);
}

function subtitleCheck(clip) {
  const r = clip.subtitle_review || {};
  if (!(r.findings || []).length) return null;
  const play = (at) => {                     // jump the clip's own player to just before the moment
    const v = document.querySelector('#clip-editor .stage video');
    if (!v) return;
    v.currentTime = Math.max(0, at - 1);
    v.play().catch(() => {});
  };
  const items = r.findings.map((f) => h('li', {}, `${when(f)}: "${f.phrase}" ${f.kind === 'fit'
    ? 'does not fit inside the area platforms leave free (shorten it)' : `heard ${f.copies} times`}. `,
    f.at != null ? h('button', { type: 'button', class: 'btn small ghost', onclick: () => play(f.at) },
      `Play from ${Math.max(0, f.at - 1).toFixed(1)} s`) : null));
  if (!r.pending) {
    const at = clip.trigger?.review?.subtitles?.at;
    return h('p', { class: 'note' }, `Subtitles checked${at ? ` ${fmtTime(at)}` : ''}. The usual posting rules apply.`);
  }
  const out = h('p', { class: 'small', role: 'status' });
  if (!r.has_video) {
    return h('section', { class: 'panel', id: 'subtitle-check', 'aria-labelledby': 'sc-title' },
      h('h2', { id: 'sc-title' }, 'Subtitles to check before posting'), h('ul', {}, items),
      h('p', {}, 'There is no finished video yet, so there is nothing to check. Approve the clip or make its '
        + 'finished video under Decision, then check it here. This clip is not posted until you do.'));
  }
  const button = h('button', { type: 'button', class: 'btn' }, 'Mark subtitles as checked');
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      await post(`/clips/${clip.id}/subtitle-review/checked`, { token: r.token });
      window.dispatchEvent(new Event('lc:subtitle-review'));
      toast('Subtitles marked as checked.');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    } catch (e) {
      out.textContent = e instanceof ApiError ? e.message : String(e);
      button.disabled = false;
    }
  });
  return h('section', { class: 'panel', id: 'subtitle-check', 'aria-labelledby': 'sc-title' },
    h('h2', { id: 'sc-title' }, 'Subtitles to check before posting'),
    h('p', {}, 'These words may have been repeated by mistake, or would sit under the buttons or caption a '
      + 'platform adds. This clip is not posted, by any route, until you check it.'),
    h('ul', {}, items),
    h('p', {}, 'Play the clip around these times. If a word is wrong, fix it in the captions below and save (that makes '
      + 'a new video to check). Then mark the subtitles as checked.'),
    h('p', { class: 'small' }, 'After the check the usual posting rules apply: with Automatic posting it may be posted; '
      + 'anything already waiting for you still needs Post. Opening this page posts nothing.'),
    button, out);
}

async function renderClip(main, id) {
  const enc = encodeURIComponent(id);
  const [clip, presets, dests, channels, presetSchema] = await Promise.all([
    get(`/clips/${enc}`),
    get('/presets').then((d) => list(d, 'presets')).catch(() => []),
    get('/destinations').then((d) => list(d, 'destinations')).catch(() => []),
    get('/channels').then((d) => list(d, 'channels')).catch(() => []),
    get('/presets/schema').catch(() => null)]);
  const current = channels.find((c) => c.id === clip.channel_id);
  const chName = clip.channel_name || (current && channelName(current)) || '';
  const status = clipStatus(clip);
  const history = h('div');
  const trail = h('div');
  // Every look at this clip's state takes a turn (an action looks again when its own answer is in), and an answer
  // is applied only while its turn is still the latest. So one that was already on its way cannot undo what a
  // later action or a later look found (a rejection, a removal).
  let turn = 0;
  const video = h('video', { controls: true, preload: 'metadata', hidden: true, 'aria-label': `Preview of ${clipName(clip, chName)}` });
  const noVideo = h('p', {}, 'The video is not ready yet. It appears here when rendering finishes.');
  // the finished video in the clip's language, if one exists; nothing is requested before it does
  const finalUrl = () => ((clip.media && clip.media.final) || {})[langOf(clip)] || null;
  let requestedSource = null;
  function showMedia(reload = false) {
    const src = finalUrl() || Object.values(clip.media?.final || {})[0] || clip.media?.preview || null;
    if (src === requestedSource && !reload) return;
    requestedSource = src;
    video.hidden = !src;
    noVideo.hidden = Boolean(src);
    delete video.dataset.fallback;
    if (src) video.src = src;
    else video.removeAttribute('src');
  }
  video.addEventListener('error', () => {
    if (clip.media && clip.media.preview && !video.dataset.fallback && video.getAttribute('src') !== clip.media.preview) {
      video.dataset.fallback = '1';
      video.src = clip.media.preview;
      return;
    }
    video.hidden = true;
    noVideo.hidden = false;
  });
  showMedia();

  // the per-clip override: trim (seconds from the current clip start), titles and captions per language,
  // framing, preset. Only changed values are sent.
  const len = duration(clip);
  const tin = textField({ label: 'Start (seconds)', type: 'number', value: 0, step: '0.1',
    help: 'Move the start, in seconds from the current start. Negative values reach back into the recording.' });
  const tout = textField({ label: 'End (seconds)', type: 'number', value: len ?? '', step: '0.1',
    help: 'Where the clip ends, in seconds from the current start. Must be at least 2 seconds after the start.' });
  const caps = clip.captions || {};
  const langs = Object.keys(caps).filter((l) => LANG_NAMES[l] && caps[l] && caps[l].status === 'ready');
  const titles = langs.map((l) => [l, textField({ label: `Title (${LANG_NAMES[l]})`, value: caps[l].title || '', maxlength: 100,
    help: 'The hook text shown at the start of the clip and used when it is posted.' })]);
  const srts = Object.keys(clip.srt || {}).map((l) => [l, textField({ label: `Captions (${LANG_NAMES[l] || l}, SRT)`, type: 'textarea',
    value: clip.srt[l], spellcheck: 'false', help: 'The burned-in captions as SRT text. Fix the words; keep the timing lines.' })]);
  const layout = selectField({ label: 'Framing', value: '', help: 'How the stream is framed in the vertical video.',
    options: LAYOUTS.map(([value, label]) => ({ value, label })) });
  const preset = selectField({ label: 'Preset', value: clip.preset_id, help: 'Choose the video size, framing, caption style and title duration.',
    options: presets.length ? presets.map((p) => ({ value: p.id, label: p.name || p.id })) : [{ value: clip.preset_id || 'default', label: clip.preset_id || 'Default' }] });
  // partial preset values for this clip only (sent as `overrides`); the form starts from the clip's effective values
  const H = schemaHelp(presetSchema);
  const v = clip.values || {};
  const at = (a, b, dflt) => ((v[a] || {})[b] ?? dflt);
  const ovr = {
    crf: textField({ label: 'Video quality (CRF)', type: 'number', min: 0, max: 51, step: 1, value: at('encode', 'render_crf', 21), help: H('encode.render_crf') }),
    height: textField({ label: 'Video height (pixels)', type: 'number', min: 240, max: 4320, step: 1, value: at('encode', 'final_height', 1920), help: H('encode.final_height') }),
    capSize: textField({ label: 'Caption size', type: 'number', min: 0.01, max: 0.3, step: 0.001, value: at('captions', 'size_frac', 0.068), help: H('captions.size_frac') }),
    capPos: selectField({ label: 'Caption position', value: String(at('captions', 'alignment', 2)), help: H('captions.alignment'),
      options: [['2', 'Bottom'], ['5', 'Middle'], ['8', 'Top']].map(([value, label]) => ({ value, label })) }),
  };
  const titleOn = switchField({ label: 'Show the title over the start of the clip', checked: at('title', 'duration_s', 2.8) > 0, help: H('title.duration_s') });
  const overrides = () => {
    const out = {};
    const put_ = (a, b, val) => { out[a] = { ...(out[a] || {}), [b]: val }; };
    const num = (f, a, b, dflt) => { if (f.input.value !== '' && Number(f.input.value) !== Number(at(a, b, dflt))) put_(a, b, Number(f.input.value)); };
    num(ovr.crf, 'encode', 'render_crf', 21);
    num(ovr.height, 'encode', 'final_height', 1920);
    num(ovr.capSize, 'captions', 'size_frac', 0.068);
    if (Number(ovr.capPos.input.value) !== Number(at('captions', 'alignment', 2))) put_('captions', 'alignment', Number(ovr.capPos.input.value));
    const was = at('title', 'duration_s', 2.8) > 0;
    if (titleOn.input.checked !== was) put_('title', 'duration_s', titleOn.input.checked ? (at('title', 'duration_s', 0) || 2.8) : 0);
    return out;
  };
  const lookBox = h('fieldset', { class: 'form-group', id: 'clip-look' },
    h('legend', {}, 'Look of this clip only'),
    h('p', { class: 'help', style: 'margin-bottom: 8px' }, 'These values replace the preset for this clip. Leave them as they are to keep the preset.'),
    h('div', { class: 'inline-fields' }, ovr.crf.el, ovr.height.el, ovr.capSize.el, ovr.capPos.el), titleOn.el);
  const err = h('p', { class: 'error', id: 'render-err', role: 'alert' });
  const part = (title, ...kids) => h('div', { class: 'form-group', role: 'group', 'aria-label': title }, h('h3', {}, title), kids);
  const renderBtn = h('button', { type: 'submit', class: 'btn primary', help: 'Make the video again with these changes. Your changes win over every format, rule and preset.' }, 'Render again');
  const editor = h('form', { class: 'panel', novalidate: true, 'aria-labelledby': 'ov-title' },
    h('h2', { id: 'ov-title' }, 'Change this clip'),
    h('p', { class: 'help' }, 'Changes here apply to this clip only and override everything else.'),
    part('Trim', h('div', { class: 'inline-fields' }, tin.el, tout.el)),
    titles.length || srts.length ? part('Title and captions', titles.map(([, f]) => f.el), srts.map(([, f]) => f.el)) : null,
    part('Framing and preset', layout.el, preset.el),
    lookBox, h('div', { class: 'row form-actions' }, renderBtn, err));
  editor.addEventListener('submit', busy(renderBtn, async (e) => {
    e.preventDefault();
    err.textContent = '';
    const a = Number(tin.input.value);
    const b = Number(tout.input.value);
    const body = {};
    if (tin.input.value !== '0' || (len !== undefined && b !== len)) {
      if (!(b - a >= 2)) { err.textContent = 'The end must be at least 2 seconds after the start.'; tout.input.focus(); return; }
      body.trim = [a, b];
    }
    const changed = (pairs, base) => Object.fromEntries(pairs.filter(([l, f]) => f.input.value !== base(l)).map(([l, f]) => [l, f.input.value]));
    const t = changed(titles, (l) => caps[l].title || '');
    const s = changed(srts, (l) => clip.srt[l]);
    if (Object.keys(t).length) body.title = t;
    if (Object.keys(s).length) body.srt = s;
    if (layout.input.value) body.layout = { mode: layout.input.value };
    if (preset.input.value && preset.input.value !== clip.preset_id) body.preset_id = preset.input.value;
    const ov = overrides();
    if (Object.keys(ov).length) body.overrides = ov;
    if (!Object.keys(body).length) { err.textContent = 'Nothing changed yet.'; return; }
    try {
      const r = await post(`/clips/${enc}/render`, body);
      turn += 1;                                 // no new look follows here: an older answer must not undo "Rendering"
      toast(r.status === 'already_rendered' ? 'Already up to date.' : 'Rendering again. This takes a minute or two.');
      clip.rendering = r.status !== 'already_rendered';
      statusSlot.replaceChildren(pill(CLIP_STATES, clipStatus(clip)));
    } catch (ex) {
      err.textContent = ex instanceof ApiError ? Object.values(ex.fields).join(' ') || ex.message : ex.message;
    }
  }));

  // review: the gameplay check and selection can hold a clip; the user decides
  const reviewOut = h('p', { class: 'small', role: 'status', 'aria-live': 'polite', tabindex: '-1' });
  const review = (approved) => actionButton(approved ? 'Approve' : 'Reject',
    approved ? 'Approve this clip. Its finished video is made if there is none yet, and it goes to posting if no rule still holds it.' : 'Mark this clip as not suitable. It is not posted, and its video files are deleted from this computer (unless an upload still needs them or they are shared). That cannot be undone.',
    `review-${approved}`, async () => {
      if (!approved && !await confirmDialog({ title: 'Reject this clip?', body: 'It will not be posted, and its video '
        + 'files are deleted from this computer unless an upload still needs them. This cannot be undone.',
      ok: 'Reject and delete', danger: true })) return;
      const r = await post(`/clips/${enc}/review`, { approved });
      clip.trigger = { ...clip.trigger, selection: r.selection, review: { ...clip.trigger?.review, gameplay: r.evidence } };
      if (r.media?.removed) {
        clip.media = { preview: null, final: {} };
        clip.trigger.media_removed = { why: 'rejected' };
        showMedia();
      }
      making = Boolean(r.making);                  // the app makes the missing video, then asks the rules again
      if (making) clip.rendering = true;
      updateDecision();
      reviewOut.textContent = r.making ? 'Approved. The finished video is being made; it goes to posting if no rule still holds it.'
        : approved ? (r.published && r.published.length ? 'Approved and sent to posting.' : 'Approved.')
        : 'Rejected.' + (r.media ? (r.media.removed ? ` Its files were deleted (${(r.media.freed_bytes / 1048576).toFixed(1)} MB freed).` : ` Its files stay: ${r.media.kept_because}.`) : '');
      await loadHistory();
    }, approved ? undefined : 'btn small danger');
  // a held clip has no finished video until someone wants it: making one is the app's heaviest work
  let making = false;                            // this page asked for it and has not said how it went
  const finalLang = () => clip.captions?.policy?.render_default || langOf(clip);
  const canMake = () => clip.status === 'ready' && !clip.rendering && !Object.keys(clip.media?.final || {}).length
    && ['ready', 'no_speech', 'no_audio'].includes(clip.captions?.[finalLang()]?.status);
  const makeVideo = actionButton('Make the finished video', 'Make the full-size video of this clip without approving it. This takes a minute or two; then you can post it. If no rule holds the clip any more, it goes to posting.', 'make-final', async () => {
    turn += 1;                                   // an older answer must not undo "Rendering"
    await post(`/clips/${enc}/render`, { lang: finalLang() });
    turn += 1;
    clip.rendering = making = true;
    updateDecision();
    reviewOut.textContent = 'Making the finished video. This takes a minute or two.';
    reviewOut.focus();                           // the button just pressed is gone
  });
  const postAnyway = actionButton('Post anyway', 'Send the finished clip to posting whatever the format or rules decided.', 'publish', async () => {
    const deliveries = async () => list(await get(`/publish/deliveries?clip_id=${enc}`), 'deliveries').filter((d) => !d.test);
    const before = new Set((await deliveries()).map((d) => d.id));
    await post(`/clips/${enc}/publish`, {});
    const after = await deliveries();
    reviewOut.textContent = postResult(after.filter((d) => !before.has(d.id)), after);
    await loadHistory();
  });
  const decision = h('div');
  const rejected = () => clip.trigger?.review?.gameplay?.state === 'rejected';
  // a cleanup removed the files: nothing here can be played, changed or posted any more, the history stays
  const removed = () => clip.status === 'expired' || Boolean(clip.trigger?.media_removed);
  const reviewActions = h('div', { class: 'row', style: 'margin-top: 8px' }, review(true), review(false), makeVideo, postAnyway);
  function updateDecision() {
    const reasons = Object.entries(clip.trigger?.selection || {}).map(([lang, item]) =>
      `${LANG_NAMES[lang] || lang}: ${item.decision}${item.reasons?.length ? ` (${item.reasons.join('; ')})` : ''}`);
    // the subtitle check holds the clip whatever an earlier decision said (it may predate the check)
    const held = clip.subtitle_review?.pending
      ? h('p', { class: 'small' }, 'Held: the subtitles need a check before this clip can be posted (see below).') : null;
    decision.replaceChildren(held || '', routedNote(clip.trigger?.routing), pageNote(clip, chName),
      clip.posting ? h('p', { class: 'small', id: 'posting-outcome' }, `Posting: ${clip.posting.summary}.`,
        Object.entries(clip.posting.platforms || {}).filter(([, v]) => v.url).map(([p, v]) => [' ',
          h('a', { href: v.url, target: '_blank', rel: 'noopener noreferrer', help: `Open the post on ${p}.` }, `Open the ${p} post`)])) : '',
      reasons.length ? h('ul', { class: 'small' }, reasons.map((r) => h('li', {}, r)))
        : h('p', { class: 'small muted' }, 'No posting decision yet.'));
    statusSlot.replaceChildren(pill(CLIP_STATES, clipStatus(clip)));
    reviewActions.hidden = clip.status !== 'ready' || removed();
    makeVideo.hidden = rejected() || !canMake();
    postAnyway.hidden = rejected() || !Object.keys(clip.media?.final || {}).length;
    editor.hidden = removed();
    if (removed()) {
      // a date only where the app deleted the files itself; a folder that was merely not found has none
      const note = clip.trigger?.media_removed || {};
      const what = note.missing ? 'The video files were not found in the storage folder'
        : note.at ? `The video files were removed from this computer on ${fmtTime(note.at)}`
          : 'The video files are no longer on this computer';
      noVideo.textContent = `${what}${note.why && !note.missing ? ` (${note.why})` : ''}. It cannot be played, changed or posted. The record of where it was posted is kept below.`;
    }
  }

  async function loadHistory() {
    const mine = ++turn;
    if (!removed()) {                            // also while it is ready: a cleanup can remove it while this page is open
      const fresh = await get(`/clips/${enc}`);
      if (mine !== turn) return;
      const finished = clip.rendering && !fresh.rendering && fresh.status === 'ready';
      Object.assign(clip, fresh);
      showMedia(finished);
      updateDecision();
      if (finished) {
        drawChecks();                            // a new video can bring checks of its own
        const made = clip.captions?.[finalLang()] || {};
        if (making) reviewOut.textContent = Object.keys(clip.media?.final || {}).length ? 'The finished video is ready.'
          : made.final_status === 'failed' ? `The finished video could not be made: ${made.final_error || 'unknown error'}`
            : 'The finished video is not made yet.';
        making = false;
      }
    }
    framing.refresh().catch(() => {});           // the framing panel follows the same look (removal, edits, auto previews)
    avatar.refresh();
    const [rows, steps] = await Promise.all([get(`/publish/deliveries?clip_id=${enc}`).then((d) => list(d, 'deliveries')),
      get(`/clips/${enc}/trail`).catch(() => null)]);
    if (mine !== turn) return;
    if (steps) patch(trail, trailView(steps));
    const used = new Set(rows.map((d) => d.destination_id));
    // posting needs the finished video in the clip's language
    const allowed = !rejected() && !removed() && clip.status === 'ready' && finalUrl() ? dests.filter((d) => !used.has(d.id) && (d.test || (d.enabled && !clip.page?.name)) && d.status === 'connected') : [];
    patch(history, [
      rows.length ? h('div', { class: 'table-wrap' }, h('table', {},
        // three columns fit beside the editor and on a phone: the time sits under the name, the result under the state
        h('thead', {}, h('tr', {}, ['Destination', 'Status', 'Actions'].map((x) => h('th', { scope: 'col' }, x)))),
        h('tbody', {}, rows.map((d) => h('tr', {},
          h('td', {}, destName(d), h('div', { class: 'small muted' }, fmtTime(d.updated_at || d.created_at))),
          h('td', {}, pill(DELIVERY_STATES, d.status),
            d.url ? h('div', {}, h('a', { class: 'act', href: d.url, target: '_blank', rel: 'noopener noreferrer', help: 'Open the post on the site in a new tab.' }, 'Open post'))
              : d.last_error ? h('div', { class: 'error' }, d.last_error) : null),
          h('td', {}, h('div', { class: 'row' }, deliveryActions(d, loadHistory, rejected() || removed()))))))))
        : h('p', { class: 'muted' }, 'Not posted anywhere yet.'),
      allowed.length ? h('div', { class: 'row', style: 'margin-top: 12px' }, h('span', { class: 'small muted' }, 'Also post to:'),
        allowed.map((d) => postNewButton(clip, d, loadHistory))) : null]);
  }

  const statusSlot = h('span', {}, pill(CLIP_STATES, status));
  const framing = framingPanel(clip, enc, removed);
  const avatar = avatarPanel(clip, enc, chName, removed, () => loadHistory());
  const checks = h('div', { style: 'display: contents' });
  const drawChecks = () => checks.replaceChildren(...[subtitleCheck(clip), talkCheck(clip)].filter(Boolean));
  drawChecks();
  updateDecision();
  main.append(
    titleRow(clipName(clip, chName), h('p', {}, `${clipTitle(clip)} · ${fmtTime(clip.created_at)} · ${fmtDuration(len)} · `, statusSlot),
      h('a', { class: 'btn ghost', href: '#/clips', help: 'Back to the clip library.' }, 'All clips')),
    h('div', { id: 'clip-editor', class: 'grid-main wide-side' },
      h('div', { class: 'stack' }, h('div', { class: 'stage' }, video, noVideo),
        clip.error ? h('p', { class: 'note bad' }, clip.error) : null,
        checks,
        h('section', { class: 'panel', 'aria-labelledby': 'rv-title' }, h('h2', { id: 'rv-title' }, 'Decision'),
          decision,
          reviewActions, reviewOut),
        framing.el,
        avatar.el,
        h('section', { class: 'panel', 'aria-labelledby': 'dh-title' }, h('h2', { id: 'dh-title' }, 'Where it was posted'), history),
        h('section', { class: 'panel', id: 'clip-trail', 'aria-labelledby': 'wh-title' }, h('h2', { id: 'wh-title' }, 'What happened'), trail)),
      editor));
  await loadHistory();
  const stopHistory = poll(loadHistory, 8000);
  return () => { stopHistory(); framing.stop(); };
}

// GET /api/clips/{id}/trail: each stage with its status and last reason, then the next step. Read-only.
// A companion sender's receipt can carry its public link (https on the network's own domain, checked by the server).
const STEP = { moving: 'in progress', none: 'nothing recorded', handed: 'handed to the companion sender',
  posted: 'public', cooling: 'cooling down', unverified: 'link not verified', unknown: 'outcome unknown' };
function trailView(t) {
  return [h('p', { id: 'trail-next' }, h('strong', {}, 'Next step: '), t.next),
    h('ol', { class: 'small' }, t.stages.map((s) => h('li', { 'data-stage': s.key }, h('strong', {}, s.title), ' ',
      s.delivery ? pill(DELIVERY_STATES, s.status) : h('span', { class: 'muted' }, STEP[s.status] || s.status),
      s.reason ? ` · ${s.reason}` : '',
      !s.delivery && s.url ? [' · ', h('a', { href: s.url, target: '_blank', rel: 'noopener noreferrer' }, 'Open the public post')] : '')))];
}

// Automatic framing: a PRIVATE preview (camera on top, game filling the rest). Never posted: posting, Automatic
// included, keeps sending the standard video. Everything it makes stays in the clip's framing/ folder.
const POSTED_LOOK = { fill: 'automatic framing: camera on top, the game filling the rest', split: 'camera on top, the whole game frame below',
  fit: 'the whole frame', crop: 'a centre crop', stack: 'camera and game stacked' };
function framingPanel(clip, enc, removed) {
  const status = h('p', { class: 'small', role: 'status', 'aria-live': 'polite' }, 'Looking for a framing preview…');
  const posted = h('p', { class: 'small' });
  const why = h('div');
  const video = h('video', { controls: true, preload: 'metadata', hidden: true, 'aria-label': 'Automatic framing preview (private)',
    style: 'display: block; width: 100%; max-width: 100%; max-height: 70vh; object-fit: contain; margin: 8px auto 0; background: #000; border-radius: 8px' });
  const out = h('p', { class: 'error', role: 'alert' });
  // the buttons follow the job itself (refresh disables them while it runs), not only the request
  const make = (size) => async () => {
    out.textContent = '';
    previewBtn.disabled = fullBtn.disabled = true;
    try { await post(`/clips/${enc}/framing`, { size }); } catch (e) { out.textContent = e.message; }
    await refresh().catch(() => {});
  };
  const previewBtn = h('button', { type: 'button', class: 'btn small', help: 'Make a private comparison preview of this clip with automatic framing. Nothing is posted and the finished video is not changed.' }, 'Make private preview');
  const fullBtn = h('button', { type: 'button', class: 'btn small ghost', help: 'Make the same private comparison at full size. It is not posted.' }, 'Make private full-size version');
  const fullLink = h('a', { class: 'btn small ghost', hidden: true, download: '', 'aria-label': 'Download the private full-size version' }, 'Download full size');
  previewBtn.addEventListener('click', make('preview'));
  fullBtn.addEventListener('click', make('full'));
  const el = h('section', { class: 'panel', id: 'clip-framing', 'aria-labelledby': 'fr-title' },
    h('h2', { id: 'fr-title' }, 'Automatic framing'),
    posted,
    h('h3', {}, 'Private comparison preview'),
    h('p', { class: 'small' }, 'Optional: this clip with the camera on top and the game filling the rest. The preview is a separate private file and is never posted.'),
    status, why, video,
    h('div', { class: 'row', style: 'margin-top: 8px' }, previewBtn, fullBtn, fullLink), out);
  let shownUrl = null;
  let timer = null;
  // a preview that is no longer current: stop playback, drop what was buffered, and remove the download link
  function unload() {
    shownUrl = null;
    video.pause();
    video.removeAttribute('src');
    video.load();
    video.hidden = true;
    fullLink.hidden = true;
    fullLink.removeAttribute('href');
  }
  async function refresh() {
    clearTimeout(timer);
    if (removed()) {                              // nothing here can be shown any more: drop the player and the link
      el.hidden = true;
      unload();
      return;
    }
    let s;
    try { s = await get(`/clips/${enc}/framing`); } catch (e) { status.textContent = `The framing preview cannot be checked right now (${e.message}).`; return; }
    const look = POSTED_LOOK[s.posting_layout?.mode] || s.posting_layout?.mode || 'the standard layout';
    const pl = s.posting_layout || {};
    const finals = Object.entries(s.finals || {});
    const name = (m) => POSTED_LOOK[m] || m || 'the standard layout';
    const parts = finals.map(([lg, x]) => (finals.length > 1 ? `${LANG_NAMES[lg] || lg}: ${name(x.mode)}` : name(x.mode)));
    const skipped = finals.map(([, x]) => x.framing_skipped).find(Boolean) || pl.framing_skipped;
    // what posting sends is the finished video; before it exists nothing is promised
    posted.textContent = (finals.length ? `Finished video (what posting sends, also in Automatic mode): ${parts.join('; ')}.`
      : pl.asked ? 'No finished video yet. Automatic framing is asked for: it is used if this clip qualifies when the video is made, otherwise the standard layout is used.'
        : 'No finished video yet; it will use the standard layout.')
      + (skipped ? ` Automatic framing was asked for but not used: ${skipped}.` : '');
    const d = s.decision;
    const pv = s.outputs.preview;
    const running = s.state === 'running';
    status.textContent = running ? `Making the ${s.running_size === 'full' ? 'full-size version' : 'framing preview'}… This can take a minute.`
      : s.state === 'failed' ? `The framing preview could not be made: ${s.error}`
        : s.state === 'stale' ? 'Out of date: the clip changed since this preview was made. Make it again.'
          : s.state === 'ready' ? `Preview made ${fmtTime(pv?.made_at || s.outputs.full?.made_at)}.` : 'No framing preview yet.';
    why.replaceChildren(d ? h('ul', { class: 'small' },
      h('li', {}, d.status === 'automatic' ? 'Framed automatically.' : 'Needs a person to look: the framing is uncertain.'),
      d.camera ? h('li', {}, `Camera found: ${Math.round(d.camera.inset[0] * 100)}–${Math.round((d.camera.inset[0] + d.camera.inset[2]) * 100)} % of the width.`) : null,
      d.game ? h('li', {}, `Game: ${d.game.note}.`) : null,
      [...(d.uncertain || []), ...(d.fallbacks || [])].map((r) => h('li', {}, r))) : '');
    const full = s.outputs.full && !s.outputs.full.stale ? s.outputs.full.url : null;
    const url = (pv && !pv.stale ? pv.url : null) || full;              // a full-size version alone is shown too
    if (url !== shownUrl) {
      if (url) { shownUrl = url; video.hidden = false; video.src = url; } else unload();
    }
    fullLink.hidden = !full;
    if (full) fullLink.href = full; else fullLink.removeAttribute('href');
    previewBtn.textContent = pv ? 'Make the private preview again' : 'Make private preview';
    previewBtn.disabled = running || clip.status !== 'ready';
    fullBtn.disabled = running || clip.status !== 'ready';
    if (running) timer = setTimeout(() => { refresh().catch(() => {}); }, 2000);
  }
  refresh().catch(() => {});
  return { el, refresh, stop: () => clearTimeout(timer) };
}

// The streamer's avatar: a drawn figure instead of a camera (GET /api/clips/{id} `avatar`, POST
// /api/clips/{id}/avatar, GET /api/clips/{id}/avatar/preview). The app only suggests; a person answers once
// for the channel, from any of its clips. Every answer names the state this page shows (`token`), so an
// answer to an older page changes nothing.
function avatarPanel(clip, enc, chName, removed, reload) {
  const el = h('section', { class: 'panel', id: 'clip-avatar', 'aria-labelledby': 'av-title', hidden: true });
  const out = h('p', { class: 'error', role: 'alert' });
  const who = chName || 'this channel';
  let drawn = null;                                // what the panel was last drawn for
  let note = '';
  let tried = null;                                // an area the person asked to see: [left, top, width, height]
  const send = async (answer, extra = {}) => {
    out.textContent = '';
    try {
      const r = await post(`/clips/${enc}/avatar`, { answer, token: clip.avatar.token, ...extra });
      note = answer === 'look' && !r.found ? 'No avatar was found in this clip. Try another clip of this streamer, or give the area yourself below.'
        : answer === 'confirm' ? (r.rendering ? 'Saved. This clip is being made again with the avatar on top.' : 'Saved for new clips. This clip keeps its video.') : '';
      clip.avatar = r.avatar;
      tried = null;
    } catch (e) {
      out.textContent = e.message;
    }
    draw();
    await reload().catch(() => {});
  };
  const button = (label, help, fn, cls = 'btn small') => {
    const b = h('button', { type: 'button', class: cls, help }, label);
    b.addEventListener('click', busy(b, fn));
    return b;
  };
  const show = (...parts) => el.replaceChildren(...parts.filter(Boolean));   // replaceChildren would print a null
  function draw() {
    const av = clip.avatar;
    const gone = removed();
    const key = JSON.stringify([av || null, gone, note, tried]);
    if (key === drawn) return;                     // the same state: the picture is not asked for again
    drawn = key;
    const answered = av && (av.state === 'confirmed' || av.state === 'rejected');
    el.hidden = !av || (gone && !answered);        // looking and confirming need the clip's files; undoing does not
    if (el.hidden) return;
    const title = h('h2', { id: 'av-title' }, 'Streamer\'s avatar');
    const said = note ? h('p', { class: 'small', role: 'status' }, note) : null;
    if (answered) {
      const from = av.clip_id ? h('a', { href: `#/clips/${av.clip_id}`, help: 'Open the clip the answer was given on.' }, `clip ${av.clip_id}`) : 'another clip';
      show(title, said,
        av.state === 'confirmed'
          ? h('p', {}, `The avatar of ${who} was confirmed on `, from, '. New clips are framed with it on top when the app finds it in them, and wait for you when it does not.')
          : h('p', {}, `Avatar suggestions are off for ${who}: on `, from, ' the suggested figure was marked as not the streamer.'),
        h('div', { class: 'row' }, av.state === 'confirmed'
          ? button('Undo for this channel', 'New clips of this channel go back to the layout they had before. Videos already made stay as they are.', () => send('undo'), 'btn small ghost')
          : button('Suggest again', 'Let the app suggest an avatar for this channel again.', () => send('undo'), 'btn small ghost')),
        out);
      return;
    }
    const box = tried || av.box || null;
    const names = ['Left', 'Top', 'Width', 'Height'];
    const fields = names.map((label, i) => textField({ label, type: 'number', min: 0, max: 1, step: '0.01', value: box ? box[i] : '',
      help: 'From 0 to 1.' }));
    fields.forEach((f) => { f.el.style.flex = '1 1 90px'; f.el.style.margin = '0'; });   // four beside each other, two on a phone
    const given = () => fields.map((f) => Number(f.input.value));
    const complete = () => fields.every((f) => f.input.value !== '');
    const changed = () => complete() && (!av.box || given().some((v, i) => v !== av.box[i]));
    const picture = box ? h('img', { alt: 'This clip framed with the avatar area on top', src: `/api/clips/${enc}/avatar/preview${tried ? `?box=${tried.join(',')}` : ''}`,
      style: 'display: block; max-width: 100%; max-height: 60vh; margin: 8px auto; border-radius: 8px; background: #000' }) : null;
    if (picture) picture.addEventListener('error', () => { out.textContent = 'The picture could not be made for this area. Check that it lies inside the picture.'; });
    const tryIt = button('Show this area', 'Show this clip framed with the area you entered. Nothing is saved.', async () => {
      if (!complete()) { out.textContent = 'Enter left, top, width and height first.'; return; }
      out.textContent = '';
      tried = given();
      draw();
    }, 'btn small ghost');
    const yes = button(av.state === 'proposed' ? 'Yes, this is the streamer' : 'Use this area',
      `Frame new clips of ${who} with this area on top. The app checks each clip for the avatar and holds the clip when it is not there. This clip is made again the same way if it was waiting for its layout.`,
      () => (complete() ? send('confirm', changed() ? { box: given() } : {}) : Promise.resolve(void (out.textContent = 'Enter left, top, width and height first.'))));
    const by = h('details', { open: av.state === 'none' && Boolean(tried || note) },   // after a look that found nothing
      h('summary', { help: 'Enter the area that holds the avatar yourself, and see this clip framed with it before you confirm.' },
        av.state === 'proposed' ? 'Change the area' : 'Give the area yourself'),
      h('p', { class: 'small' }, 'The area that holds the whole avatar, head included, in shares of the picture: 0 is the left or top edge, 1 the right or bottom edge.'),
      h('div', { class: 'row', style: 'align-items: flex-start' }, fields.map((f) => f.el)),
      h('div', { class: 'row' }, tryIt, av.state === 'none' ? yes : null));
    show(title, said,
      av.state === 'proposed'
        ? h('p', {}, `This part of the picture stays on screen and moves a little, like a drawn avatar (seen in ${av.seen[0]} of ${av.seen[1]} looks at this clip). It can also be a game character or a camera the app did not recognise, so it is only a suggestion. The picture shows this clip framed with it on top.`)
        : h('p', {}, 'If this streamer shows a drawn avatar instead of a camera, the app can look for it in this clip. Nothing changes until you confirm.'),
      picture,
      h('div', { class: 'row' },
        av.state === 'proposed' ? yes : button('Look for an avatar', 'Search this clip for a drawn figure that stays on screen. This can take a minute and changes nothing.', () => send('look')),
        av.state === 'proposed' ? button('No, not the streamer', `Keep this clip as it is and stop suggesting avatars for ${who}. You can turn suggestions on again here.`, () => send('reject'), 'btn small ghost') : null),
      by, out);
  }
  return { el, refresh: draw };
}

function postNewButton(clip, dest, refresh) {
  return actionButton(dest.test ? 'Test destination' : dest.label,
    dest.test ? 'Send it to the test destination. Nothing is posted anywhere.' : `Post this clip to ${dest.label}.`,
    `new-${dest.id}`, async () => {
      await post('/publish/post', { clip_id: clip.id, destination_id: dest.id, language: langOf(clip) });
      toast('Sent for posting.');
      await refresh();
    });
}

// Which accounts get this clip: a page and why, or the main accounts once there are pages (live_clipper/publish/pages.py).
function pageNote(clip, creator) {
  if (!clip.page) return '';
  const why = { creator: creator ? `the creator is ${creator}` : 'of its creator', format: `the content type is ${clip.trigger?.format_id}` };
  return h('p', { class: 'small', id: 'clip-page' }, clip.page.name
    ? `Goes to ${clip.page.name}, because ${clip.page.by.map((b) => why[b]).join(' and ')}.` : 'Goes to your main accounts. No page asks for it.');
}

// How this clip's format was chosen when it was captured (live_clipper.routing); nothing for older clips.
function routedNote(r) {
  if (!r) return '';
  if (r.held) return h('p', { class: 'small' }, `Held: the game could not be chosen automatically (${r.held}). Check the clip and post it yourself if it fits.`);
  if (r.by === 'channel') return h('p', { class: 'small muted' }, `Format: ${r.format_id}, the channel's own choice.`);
  return h('p', { class: 'small muted' }, `Format: ${r.format_id}, chosen from the live category "${r.category}".`);
}
