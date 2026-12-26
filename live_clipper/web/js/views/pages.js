// Pages, on Destinations: sets of accounts (one Metricool brand each) that get the clips the user chose for them by
// creator, by content type or by both. Everything else goes to the main accounts (live_clipper/publish/pages.py).

import { del, get, list, post, put } from '../api.js';
import { extLink, stepList } from '../connect.js';
import { DEST_NAMES, channelName, platformName } from '../labels.js';
import { btn, busy, choiceGroup, clear, confirmDialog, h, setError, textField, toast } from '../ui.js';

const plain = (s) => String(s || '').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
const or = (names) => names.join(names.length > 2 ? ', ' : ' or ').replace(/, ([^,]*)$/, ' or $1');
const PILLS = { posting: ['Posting', 'pos'], waiting: ['Waiting', 'warn'], off: ['Off', 'neutral'] };

function accounts(map) {
  const rows = Object.entries(map || {}).map(([net, name]) => h('li', {}, `${DEST_NAMES[net] || net}: `,
    net === 'youtube' ? extLink({ url: `https://www.youtube.com/channel/${encodeURIComponent(name)}`, label: 'open the channel' })
      : `@${name.replace(/^@/, '')}`));
  return h('ul', { class: 'small' }, rows);
}

// Returns the function that looks again. An open form is never redrawn by a look.
export function pagesPanel(box) {
  let known = null;                               // {pages, brands, ready, mode, channels, formats}
  let editing = false;

  const creatorsOf = (p) => p.creators.map((id) => known.channels.find((c) => c.id === id)).map((c) => (c ? channelName(c) : 'a channel you removed'));
  const typesOf = (p) => p.formats.map((id) => (known.formats.find((f) => f.id === id) || {}).name || id);
  function gets(p) {
    const who = or([...new Set(creatorsOf(p))]);
    const what = or(typesOf(p));
    return p.creators.length && p.formats.length ? `Gets ${what} clips from ${who}.`
      : p.creators.length ? `Gets every clip from ${who}.` : `Gets every ${what} clip.`;
  }

  async function act(fn, done) {
    try { await fn(); toast(done); } catch (e) { toast(e.message, true); }
    await load();
  }

  function row(p) {
    const missing = p.state === 'posting' ? Object.keys(p.accounts).filter((n) => !p.networks.includes(n)) : [];
    const off = btn('Turn off', `Stop sending new clips to ${p.name}. They go to your next matching page or your main accounts.`,
      () => act(() => put(`/publish/pages/${p.id}/enabled`, { enabled: false }), `${p.name} is off.`));
    const edit = btn(p.enabled ? 'Edit' : 'Edit or turn on', `Change which clips ${p.name} gets${p.enabled ? '' : ', check its accounts and turn it on'}.`, () => form(p));
    const remove = btn('Remove', `Remove ${p.name} from Live Clipper. Its accounts and posts stay.`, async () => {
      if (await confirmDialog({ title: `Remove ${p.name}?`, ok: 'Remove', danger: true,
        body: 'Its clips that are still waiting will not be posted. New clips go to your other pages or your main accounts. Nothing changes in Metricool: a post already scheduled there still goes out, and what was posted stays.' })) {
        await act(() => del(`/publish/pages/${p.id}`), `${p.name} removed.`);
      }
    }, 'ghost');
    const [text, tone] = PILLS[p.state];
    return h('li', { dataset: { page: p.id } }, h('div', { class: 'grow' }, h('div', { class: 'title' }, p.name),
      h('div', { class: 'small' }, gets(p)),
      p.why ? h('div', { class: 'small', role: 'status' }, p.why) : null,
      missing.length ? h('div', { class: 'small' }, `Not posting to ${or(missing.map((n) => DEST_NAMES[n]))} now.`) : null),
    h('span', { class: `pill ${tone}` }, text), h('div', { class: 'row' }, p.enabled ? off : null, edit, remove));
  }

  function draw() {
    const here = box.contains(document.activeElement);
    editing = false;
    const free = known.brands.filter((b) => !b.main && !b.used_by && Object.keys(b.accounts).length);
    const add = btn('Add a page', 'Choose the accounts, say which clips they get, then turn it on.', () => form(null), 'primary');
    clear(box, h('header', {}, h('h2', { id: 'pages-title', tabindex: '-1' }, 'Pages'), free.length ? h('div', { class: 'end' }, add) : null),
      h('p', {}, 'Send some clips to their own accounts: one creator, one game, or both. Each clip goes to one page only.'),
      h('ul', { class: 'rows' }, known.pages.map(row),
        h('li', {}, h('div', { class: 'grow' }, h('div', { class: 'title' }, 'Main accounts'),
          h('div', { class: 'small' }, known.pages.length ? 'Gets everything else.' : 'Gets every clip.')))),
      free.length ? null : h('div', { id: 'pages-how' },
        h('h3', {}, 'To add a page'),
        known.ready ? stepList([
          { text: 'In Metricool, add a brand for the new page and connect its Instagram, TikTok or YouTube account.', link: { url: 'https://app.metricool.com', label: 'Open Metricool' } },
          { text: 'Come back here. The brand shows up within about 5 minutes.' }], 'How to add a page')
          : h('p', { class: 'small' }, 'Pages post through Metricool. Choose Metricool above and start its sender first.')));
    if (here) box.querySelector('#pages-title').focus();     // the button that had it is gone
  }

  async function close() {
    draw();
    box.querySelector('#pages-title').focus();
    await load();
  }

  function form(p) {
    editing = true;
    drawn = '';
    const free = known.brands.filter((b) => !b.main && !b.used_by && Object.keys(b.accounts).length);
    const live = p && known.brands.find((b) => b.id === p.brand);
    const brand = () => (p ? live : free.find((b) => b.id === pick.value()));
    const guess = (b) => known.channels.filter((c) => [c.display_name, c.login].some((n) => plain(n).length > 3 && plain(b.name).includes(plain(n)))).map((c) => c.id);
    const pick = p ? null : choiceGroup({ legend: 'Accounts', help: 'Brands in Metricool that no page uses yet.', value: free[0].id,
      options: free.map((b) => ({ value: b.id, label: b.name, hint: Object.keys(b.accounts).map((n) => DEST_NAMES[n]).join(', ') })) });
    const shown = h('div', { id: 'page-accounts' });
    const name = textField({ id: 'page-name', label: 'Page name', help: 'What you call it here. Viewers never see it.', value: p ? p.name : free[0].name, maxlength: 60 });
    // What the page asks for but the app no longer has stays ticked: dropping it on Save would open the page to every clip.
    const gone = (ids, all, label) => ids.filter((x) => !all.some((o) => o.id === x)).map((x) => ({ value: x, label: label(x) }));
    const who = choiceGroup({ type: 'checkbox', legend: 'Creators', help: 'Tick the creators this page is about. Tick none to take every creator.',
      value: p ? p.creators : guess(free[0]), options: [...known.channels.map((c) => ({ value: c.id, label: `${channelName(c)} (${platformName(c.platform)})` })),
        ...gone(p ? p.creators : [], known.channels, () => 'A channel you removed')] });
    const what = choiceGroup({ type: 'checkbox', legend: 'Content types', help: 'Tick the types this page is about. Tick none to take every type.',
      value: p ? p.formats : [], options: [...known.formats.map((f) => ({ value: f.id, label: f.name })), ...gone(p ? p.formats : [], known.formats, (x) => x)] });
    const seen = h('div', { id: 'page-preview', role: 'status' });
    const rights = choiceGroup({ type: 'checkbox', legend: 'Permission', value: [], options: [{ value: 'yes',
      label: 'These are my accounts, and I may post these clips there', hint: 'Needed before the page can be turned on.' }] });
    const out = h('p', { class: 'error', role: 'alert' });
    const choice = () => ({ creators: who.values().map(Number), formats: what.values() });

    let turn = 0;
    async function look() {
      const mine = ++turn;
      const c = choice();
      let text = 'Tick at least one creator or content type.';
      let clips = [];
      if (c.creators.length || c.formats.length) {
        try {
          const r = await post('/publish/pages/preview', { ...c, id: p ? p.id : '' });
          clips = r.clips;
          text = r.total ? `In the last ${r.days} days this page would have got ${r.total} ${r.total === 1 ? 'clip' : 'clips'}${r.total > clips.length ? '. The newest:' : ':'}`
            : `In the last ${r.days} days no clip would have gone here.`;
        } catch (e) { text = e.message; }
      }
      if (mine === turn) clear(seen, h('p', { class: 'small' }, text), h('ul', { class: 'small' }, clips.map((x) => h('li', {}, x.title))));
    }
    const drawAccounts = () => clear(shown, brand() ? accounts(brand().accounts)
      : h('p', { class: 'note' }, 'Metricool does not show this brand now, so the page cannot be turned on. You can still edit it.'));

    let id = p ? p.id : null;                     // a page added by a first press that then failed to turn on is edited by the next
    let saving = false;
    async function save(on) {
      if (saving) return;
      out.textContent = '';
      setError(name.el, name.input.value.trim() ? '' : 'Give the page a name.');
      if (!name.input.value.trim()) { name.input.focus(); return; }
      const body = { name: name.input.value.trim(), ...choice() };
      let saved = '';
      saving = true;
      try {
        const b = brand();
        if (id) await put(`/publish/pages/${id}`, body);
        else id = (await post('/publish/pages', { ...body, brand: b.id })).id;
        saved = 'Saved, but not turned on. ';
        if (on) await put(`/publish/pages/${id}/enabled`, { enabled: true, accounts: b.accounts, acknowledged: true });
        toast(on ? `${body.name} is on. It gets clips made from now on.` : `${body.name} saved.`);
        await close();
      } catch (e) {
        out.textContent = saved + e.message;
        if (id && pick) pick.inputs.forEach((i) => { i.disabled = true; });
      } finally { saving = false; }
    }
    const turnOn = h('button', { type: 'button', class: 'btn primary', disabled: true, help: 'Save, and send clips made from now on to these accounts.' }, 'Save and turn on');
    turnOn.addEventListener('click', async () => { await busy(turnOn, () => save(true))(); turnOn.disabled = !ready(); });
    const keep = h('button', { type: 'button', class: `btn ${p && p.enabled ? 'primary' : ''}`.trim(), help: p && p.enabled ? 'Save. Clips already made keep the page they have.' : 'Save without posting anything yet.' },
      p && p.enabled ? 'Save' : 'Save, leave off');
    keep.addEventListener('click', busy(keep, () => save(false)));
    const ready = () => Boolean(rights.values().length && brand());
    rights.inputs[0].addEventListener('change', () => { turnOn.disabled = !ready(); });
    [...who.inputs, ...what.inputs].forEach((i) => i.addEventListener('change', look));
    const typed = new Set();                      // what the user filled in; another brand only replaces suggestions
    name.input.addEventListener('input', () => typed.add('name'));
    who.inputs.forEach((i) => i.addEventListener('change', () => typed.add('who')));
    if (pick) pick.inputs.forEach((i) => i.addEventListener('change', () => {
      if (!typed.has('name')) name.input.value = brand().name;
      const match = guess(brand()).map(String);
      if (!typed.has('who')) who.inputs.forEach((x) => { x.checked = match.includes(x.value); });
      rights.inputs[0].checked = false;           // it was given for the other accounts
      turnOn.disabled = true;
      drawAccounts();
      look();
    }));
    drawAccounts();
    const title = h('h2', { id: 'pages-title', tabindex: '-1' }, p ? `Edit ${p.name}` : 'Add a page');
    const step = (text, ...parts) => h('div', { class: 'stack', style: 'margin-top: var(--gap)' }, h('h3', {}, text), parts);
    clear(box, title,
      step('1. Where it posts', pick ? pick.el : null, shown, name.el),
      step('2. What it gets', h('p', { class: 'small' }, 'Tick creators, content types or both. With both, a clip must match both. If a clip fits several pages, the closest match gets it. Only English clips go to pages.'),
      who.el, what.el),
      step(p && p.enabled ? '3. Check' : '3. Check and turn on', seen, p && p.enabled ? null : rights.el, out,
      h('div', { class: 'row' }, p && p.enabled ? null : turnOn, keep,
        btn('Cancel', 'Go back without saving.', () => (saving ? null : close()), 'ghost'))));
    title.focus();
    look();
  }

  let last = 0;
  let drawn = '';
  async function load() {
    if (editing) return;
    const mine = ++last;
    try {
      const [p, channels, formats] = await Promise.all([get('/publish/pages'), get('/channels').then((d) => list(d, 'channels')),
        get('/formats').then((d) => list(d, 'formats'))]);
      if (mine !== last || editing) return;
      const sig = JSON.stringify([p, channels.map(channelName), formats.map((f) => f.name)]);
      known = { ...p, channels, formats };
      if (sig === drawn) return;                  // nothing new: keep the user's place
      drawn = sig;
      draw();
    } catch (e) {
      if (!known) clear(box, h('h2', { id: 'pages-title' }, 'Pages'), h('p', { class: 'error', role: 'alert' }, `Could not load your pages: ${e.message}`));
    }
  }
  return load;
}
