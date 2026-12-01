// The Playdates card on the Pet page (council 24 Nov; the mock-up's "Pet > Playdates"): pets from the household's other
// Matrixes come over to play, up to 3 on screen with this one's own. Who's here (Send home), Invite a pet (the
// household's Matrixes, each linked once with the PIN on its panel), an invite for this pet to answer, this pet's own
// visit (Bring home), and the settings, which save with the pet (pet.playdates) as soon as they change. The Matrix
// does the rest (bongo/playdates.py); this card asks it what's going on every few seconds.
import { api, get, post } from './api.js';
import { h, toast, toggle } from './ui.js';
import { S, onLeave, saveConfig } from './app.js';

const LENGTHS = [[15, '15 min'], [30, '30 min'], [60, '1 hour'], [0, 'Until sent home']];
const EVERY = 3000;

const mins = (s) => (s == null ? '' : s >= 60 ? `${Math.ceil(s / 60)} min left` : 'last minute');

export function playdatesCard() {
  let st = null, linking = null, busy = false, timer = 0, coming = null;   // coming: the visitor "on the way" said of
  const pill = h('span', { class: 'tag', hidden: true });
  const note = h('p', { class: 'muted small flush' }, 'Pets from your household’s other Matrixes can come over and play here, by invite. Up to 3 pets on screen at once, your own included.');
  const asks = h('div', { class: 'stack playdate-asks' });
  const here = h('div', { class: 'playdate-list', role: 'list', 'aria-label': "Who's here" });
  const hereHead = h('h3', { class: 'h3' }, "Who's here");
  const full = h('p', { class: 'tiny muted flush' });
  const invite = h('div', { class: 'playdate-list', role: 'list', 'aria-label': 'Invite a pet' });
  const settings = h('div', { class: 'stack playdate-settings' });
  const status = h('p', { class: 'tiny muted flush', role: 'status', 'aria-live': 'polite' });
  const card = h('section', { class: 'card stack', id: 'playdates', 'aria-label': 'Playdates' },
    h('div', { class: 'row between wrap gap-s' }, h('h2', { class: 'h2' }, 'Playdates'), pill), note, asks,
    h('div', { class: 'stack gap-s' }, hereHead, here),
    h('div', { class: 'stack gap-s' }, h('h3', { class: 'h3' }, 'Invite a pet'), full, invite),
    h('div', { class: 'stack gap-s' }, h('h3', { class: 'h3' }, 'Playdate settings'), settings), status);

  // a pet's face, or for a Matrix not yet linked (or whose pet hasn't said) the first letter of its name on a tile
  const face = (pet, name = '') => (pet?.face ? h('img', { class: 'playdate-face', src: pet.face, alt: '' })
    : h('span', { class: 'playdate-face placeholder', 'aria-hidden': 'true' }, (name.trim()[0] || '?').toUpperCase()));
  const row = (pet, title, sub, ...buttons) => h('div', { class: 'playdate-row', role: 'listitem' }, face(pet, title),
    h('span', { class: 'grow min0' }, h('span', { class: 'strong' }, title), h('span', { class: 'muted small block' }, sub)), ...buttons);
  const btn = (text, onclick, more = {}) => h('button', { type: 'button', class: 'btn small-btn', onclick, ...more }, text);

  async function act(fn, said) {
    if (busy) return;
    busy = true;
    try { const r = await fn(); if (said) status.textContent = typeof said === 'function' ? said(r) : said; }
    catch (e) { status.textContent = e.message; if (e.status !== 401) toast(e.message, 'error', 6000); }
    finally { busy = false; await refresh(); }
  }

  function paintAsks() {
    const kids = [];
    if (st.away) {
      const at = st.away.state === 'queued' ? `is waiting for a place at ${st.away.matrix}` : st.away.state === 'joining' ? `is on the way to ${st.away.matrix}` : `is at a playdate at ${st.away.matrix}`;
      kids.push(h('div', { class: 'note playdate-away' }, face(st.pet), h('span', { class: 'grow' }, `${st.pet.name} ${at}. Its home here waits with a sign on the wall.`),
        btn('Bring home', () => act(() => post('/api/playdates/come-home', {}), `${st.pet.name} is coming home.`))));
    }
    for (const inv of st.invites) {
      kids.push(h('div', { class: 'note playdate-invite', role: 'alert' }, face(st.pet),
        h('span', { class: 'grow' }, `${inv.matrix} invited ${st.pet.name} to play.`),
        h('span', { class: 'row gap-s' },
          btn('Yes', () => act(() => post('/api/playdates/answer', { id: inv.id, yes: true }), (r) => (r.state === 'queued' ? `${st.pet.name} is waiting for a place.` : `${st.pet.name} is off to play.`)), { class: 'btn small-btn primary' }),
          btn('No', () => act(() => post('/api/playdates/answer', { id: inv.id, yes: false }), 'Said no thanks.')))));
    }
    asks.replaceChildren(...kids);
    asks.hidden = !kids.length;
  }

  function paintHere() {
    const n = 1 + st.here.length;
    hereHead.textContent = `Who's here (${n} of ${st.most})`;
    pill.hidden = !st.here.length && !st.waiting.length;
    pill.textContent = st.here.length ? `${st.here.length} visiting` : `${st.waiting.length} waiting`;
    here.replaceChildren(
      row(st.pet, st.pet.name, st.away ? (st.away.state === 'queued' ? `Waiting for a place at ${st.away.matrix}` : `Away at ${st.away.matrix}`) : 'Lives here'),
      ...st.here.map((g) => row(g.pet, g.pet.name, `Visiting from ${g.matrix}${g.left != null ? ` · ${mins(g.left)}` : ''}`,
        btn('Send home', () => act(() => post('/api/playdates/home', { id: g.id }), `${g.pet.name} is going home.`), { 'aria-label': `Send ${g.pet.name} home` }))),
      ...st.waiting.map((g) => row(g.pet, g.pet.name, `From ${g.matrix} · waiting for a place`,
        btn('Send home', () => act(() => post('/api/playdates/home', { id: g.id }), `${g.pet.name} won't wait.`), { 'aria-label': `Send ${g.pet.name} home` }))));
  }

  function linkRow(m) {
    const pin = h('input', { type: 'text', inputmode: 'numeric', autocomplete: 'off', maxlength: 7, class: 'input playdate-pin', 'aria-label': `PIN on the ${m.name} panel`, placeholder: '000 000' });
    const go = btn('Link', () => act(async () => { await post('/api/playdates/link', { id: m.id, pin: pin.value }); linking = null; }, `Linked with ${m.name}.`), { class: 'btn small-btn primary' });
    pin.addEventListener('keydown', (e) => { if (e.key === 'Enter') go.click(); });
    setTimeout(() => pin.focus(), 0);
    return h('div', { class: 'playdate-row playdate-linking', role: 'listitem' }, face(null, m.name),
      h('span', { class: 'grow min0' }, h('span', { class: 'strong' }, m.name), h('span', { class: 'muted small block' }, `Type the PIN now on the ${m.name} panel.`)),
      pin, go, btn('Cancel', () => { linking = null; paint(); }));
  }

  function paintInvite() {
    const room = st.here.length < st.most - 1;
    const allow = st.settings.allow, out = st.away && st.away.state !== 'queued';
    full.textContent = !st.household.length ? 'No other Matrix is on this network just now. Matrixes in your household are listed here when they are switched on.'
      : !allow ? 'Visitors are switched off below.' : out ? `${st.pet.name} is out, so nobody can come over until it is back.`
        : st.bedtime ? "It's bedtime: playdates start again in the morning."
          : room ? 'Pets from Matrixes in your household, whatever size their panel is. A visitor comes in at the door.'
            : 'The screen is full: 3 pets is the most that fit. Send someone home, or invite one more to wait its turn.';
    invite.replaceChildren(...st.household.map((m) => {
      if (linking === m.id) return linkRow(m);
      if (!m.linked) {
        return row(null, m.name, m.broken ? 'Its link stopped working: link again with the PIN on its panel' : 'Not linked yet: link once with the PIN on its panel',
          btn(m.broken ? 'Link again' : 'Link', () => act(async () => { await post('/api/playdates/link/start', { id: m.id }); linking = m.id; }, `The ${m.name} panel shows a PIN.`), { 'aria-label': `Link with ${m.name}` }));
      }
      const pet = m.pet;
      const label = { here: 'Here', queued: 'Waiting', asked: 'Asked…' }[m.state] || 'Invite';
      const sub = [pet ? `${m.name} Matrix` : 'Linked', m.away ? 'out at a playdate' : null, m.allow === false ? 'visitors off there' : null].filter(Boolean).join(' · ');
      const b = btn(label, () => act(() => post('/api/playdates/invite', { id: m.id }),
        (r) => { coming = r.state === 'visiting' ? m.id : null; return r.state === 'asked' ? `Asked the ${m.name} Matrix: it shows the invite on its Pet page.` : r.state === 'queued' ? `${pet?.name || 'That pet'} is waiting for a place.` : `${pet?.name || 'That pet'} is on the way.`; }),
      { 'aria-label': `${label} ${pet?.name || m.name}`, disabled: !!m.state || !allow || !!out || st.bedtime || st.waiting.length >= st.queue_most || m.away });
      return row(pet, pet ? pet.name : m.name, sub, b, h('button', { type: 'button', class: 'btn ghost small-btn', 'aria-label': `Unlink ${m.name}`,
        onclick: () => act(() => api('DELETE', `/api/playdates/link/${m.id}`, {}), `Unlinked ${m.name}.`) }, 'Unlink'));
    }));
  }

  async function saveSettings(change) {
    const next = { ...st.settings, ...change };
    const pet = { ...(S.config.pet || { kind: 'cat' }), playdates: next };
    if (await saveConfig({ pet }, 'Playdates')) st.settings = next;
    await refresh();
  }

  function paintSettings() {
    if (settings.childElementCount) {   // (already built: only what the Matrix says now)
      settings.querySelectorAll('[data-set]').forEach((b) => b.setAttribute('aria-pressed', String(!!st.settings[b.dataset.set])));
      settings.querySelector('select').value = String(st.settings.minutes);
      const lo = settings.querySelector('.playdate-lights-out');
      lo.hidden = !st.lights_out;
      lo.textContent = st.lights_out ? `Ends at lights-out, ${st.lights_out}: that's ${st.pet.name}'s bedtime, before this Matrix's sleep hours.` : '';
      return;
    }
    const sw = (key, label, said) => {
      const t = toggle(st.settings[key], label, (on) => saveSettings({ [key]: on }));
      t.dataset.set = key;
      return h('div', { class: 'playdate-set' }, t, h('p', { class: 'tiny muted flush' }, said));
    };
    const length = h('select', { class: 'input', id: 'playdate-length', onchange: (e) => saveSettings({ minutes: Number(e.target.value) }) },
      ...LENGTHS.map(([v, t]) => h('option', { value: String(v), selected: v === st.settings.minutes }, t)));
    settings.append(
      sw('allow', 'Allow visitors', "Pets from your household's Matrixes can come and play here."),
      sw('auto_accept', 'Accept household invites automatically', 'Off: this page asks before your pet goes to a playdate.'),
      h('div', { class: 'playdate-set' }, h('label', { class: 'strong', for: 'playdate-length' }, 'Playdate length'), length,
        h('p', { class: 'tiny muted flush' }, 'Visitors go home after this, with a little wave in the last minute. House bedtime, or losing touch with the other Matrix for 15 s, always sends them home.'),
        h('p', { class: 'tiny muted flush playdate-lights-out', hidden: !st.lights_out }, st.lights_out ? `Ends at lights-out, ${st.lights_out}: that's ${st.pet.name}'s bedtime, before this Matrix's sleep hours.` : '')));
  }

  function paint() {
    if (!st) return;
    if (!st.available) {
      card.replaceChildren(h('h2', { class: 'h2' }, 'Playdates'), h('p', { class: 'muted small flush' }, "Playdates aren't running on this Matrix."));
      return;
    }
    if (coming && st.here.some((g) => g.id === coming)) { coming = null; status.textContent = ''; }   // (it's here now)
    paintAsks(); paintHere(); paintInvite(); paintSettings();
  }

  async function refresh() {
    try { st = await get('/api/playdates'); paint(); } catch (e) { if (e.status !== 401) status.textContent = `Couldn't ask the Matrix: ${e.message}`; }
  }
  refresh();
  timer = setInterval(() => { if (!busy && !linking && !document.hidden) refresh(); }, EVERY);
  onLeave(() => clearInterval(timer));
  return card;
}
