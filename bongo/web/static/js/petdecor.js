// The Decor card on the Pet page (council 24 and 30 Nov): what furnishes the pet's own home. The themes, Reset, a row
// of picture tiles per slot, Save, and "Show on the Matrix" (the home on the panel for 30 seconds, or until Stop). It has no picture
// of its own: the Pet page's one preview shows the home as picked here (``host``). Each pet keeps its own decor (config
// pet.decor.<kind>): the card follows the animal picked on the page. Nothing here knows the pieces: the Matrix says
// what each animal has (GET /api/pet/decor).
import { api, get, post } from './api.js';
import { h, toast, clone, same } from './ui.js';
import { S, onLeave, saveConfig } from './app.js';

/** The decor saved for each animal: {kind: {slot: option}} (only what differs from its own home). */
export const savedDecor = () => clone(S.config.pet?.decor || {});

/** host: { kind() (the animal picked on the page), changed() (the picked decor changed: draw the preview again) }.
 *  Returns the card, with ``decor()`` ({kind: {slot: option}} as picked here, for the preview), ``setKind(kind)`` (the
 *  page picked another animal), ``cycleAt(x, y)`` (a tap on the 64x32 home: that piece goes to the next one). */
export function decorCard(host) {
  let cat = null;                              // the catalogue (GET /api/pet/decor)
  let kind = host.kind();
  let saved = savedDecor();
  let choice = {};                             // every slot this animal has, as picked
  let showing = 0;                             // the panel's countdown timer
  let token = '';                              // the panel's hold while it shows the home
  const t0 = Date.now() / 1000;

  const edited = h('span', { class: 'pill-warn', hidden: true }, 'Not saved yet');
  const who = h('p', { class: 'muted small flush' });
  const status = h('p', { class: 'tiny muted flush decor-status', role: 'status', 'aria-live': 'polite' });
  const reset = h('button', { type: 'button', class: 'btn ghost small-btn', onclick: () => pick({ ...cat.kinds[kind].default }, 'Back to its own home.') }, 'Reset to default');
  const show = h('button', { type: 'button', class: 'btn small-btn', onclick: () => showOnMatrix() }, 'Show on the Matrix');
  const stop = h('button', { type: 'button', class: 'btn ghost small-btn', hidden: true, onclick: () => stopShowing() }, 'Stop');
  const themes = h('div', { class: 'decor-themes', role: 'group', 'aria-label': 'Themes' });
  const unused = h('p', { class: 'tiny muted flush' });
  const slots = h('div', { class: 'stack decor-slots' });
  const save = h('button', { type: 'button', class: 'btn primary', disabled: true }, 'Save');
  onLeave(() => { clearInterval(showing); stopShowing(); });   // (leaving the page also takes the preview off the panel)

  const url = (decor) => `/api/pet/decor/preview.png?${new URLSearchParams({ kind, decor: JSON.stringify(decor), t: t0.toFixed(3) })}`;
  const diff = () => (cat?.kinds[kind] ? Object.fromEntries(Object.entries(choice).filter(([s, v]) => cat.kinds[kind].default[s] !== v)) : saved[kind] || {});
  const label = (slot) => cat.kinds[kind].labels?.[slot] || cat.slots.find((s) => s.id === slot)?.name || slot;
  const option = (slot, id) => (id === 'home' ? cat.kinds[kind].own?.[slot] : cat.options[slot]?.[id]) || { name: id === 'none' ? 'None' : id };
  // what is saved for it, as the card would save it: an entry equal to its own home's piece (a hand edit) is no change
  const savedDiff = () => { const k = cat?.kinds[kind]; return Object.fromEntries(Object.entries(saved[kind] || {}).filter(([s, v]) => !k || (k.slots[s]?.includes(v) && k.default[s] !== v))); };
  const dirty = () => !same(sorted(diff()), sorted(savedDiff()));
  const sorted = (o) => Object.fromEntries(Object.entries(o).sort(([a], [b]) => (a < b ? -1 : 1)));

  function pick(next, said) {
    choice = { ...choice, ...next };
    paint();
    host.changed(true);
    if (said) status.textContent = said;
  }

  function paintThemes() {
    const k = cat.kinds[kind];
    themes.replaceChildren(...cat.themes.map((t) => {
      const set = k.themes[t.id];
      const decor = Object.fromEntries(Object.entries(set).filter(([s, v]) => k.default[s] !== v));
      return h('button', { type: 'button', class: 'decor-tile decor-theme', 'data-theme': t.id, 'aria-pressed': String(same(set, choice)),
        onclick: () => pick({ ...set }, `${t.name}: every piece it has.`) },
      h('img', { src: url(decor), alt: '', loading: 'lazy' }), h('span', null, t.name));
    }));
  }

  function paintSlots() {
    const k = cat.kinds[kind];
    const gone = cat.slots.filter((s) => !k.slots[s.id]).map((s) => s.name.toLowerCase());
    unused.textContent = gone.length ? `Not used for the ${k.title.toLowerCase()}: ${gone.join(', ')}.` : '';
    unused.hidden = !gone.length;
    slots.replaceChildren(...cat.slots.filter((s) => k.slots[s.id]).map(({ id: slot }) => {
      const now = h('span', { class: 'muted small' }, option(slot, choice[slot]).name);
      const row = h('div', { class: 'decor-row', role: 'radiogroup', 'aria-label': label(slot) },
        ...k.slots[slot].map((id) => {
          const o = option(slot, id);
          return h('button', { type: 'button', class: `decor-tile${slot === 'wallpaper' || slot === 'floor' ? ' wide' : ''}`, role: 'radio',
            'data-slot': slot, 'data-option': id, 'aria-checked': String(choice[slot] === id), title: o.name,
            onclick: () => pick({ [slot]: id }) },
          o.tile ? h('img', { src: o.tile, alt: '' }) : h('span', { class: 'decor-none', 'aria-hidden': 'true' }, '∅'),
          h('span', null, o.name));
        }));
      return h('div', { class: 'stack gap-s decor-slot', 'data-slot': slot },
        h('div', { class: 'row between' }, h('h3', { class: 'h3' }, label(slot)), now), row);
    }));
  }

  function paint() {
    if (!cat) return;
    who.textContent = `What furnishes the ${cat.kinds[kind].title.toLowerCase()}'s own home. Its bed, bowl and toy go with it to the other places. Each pet keeps its own.`;
    paintThemes();
    paintSlots();
    edited.hidden = !dirty();
    save.disabled = !dirty();
  }

  function setKind(k) {
    if (!cat) { kind = k; return; }
    kind = cat.kinds[k] ? k : cat.order[0];
    choice = { ...cat.kinds[kind].default, ...(saved[kind] || {}) };
    for (const [s, v] of Object.entries(choice)) if (!cat.kinds[kind].slots[s]?.includes(v)) choice[s] = cat.kinds[kind].default[s];
    status.textContent = '';
    paint();
  }

  /** A tap on the home's picture (64x32 room pixels): the piece under it goes to the next one this animal has. */
  function cycleAt(x, y) {
    if (!cat) return false;
    const k = cat.kinds[kind];
    const inside = (b) => x >= b[0] && x < b[2] && y >= b[1] && y < b[3];
    const slot = ['bed', 'bowl', 'toy', 'post', 'hideout', 'wallpaper', 'floor'].find((s) => k.slots[s] && cat.boxes[s] && inside(cat.boxes[s]));
    if (!slot) return false;
    const list = k.slots[slot];
    const next = list[(list.indexOf(choice[slot]) + 1) % list.length];
    pick({ [slot]: next }, `${label(slot)}: ${option(slot, next).name}`);
    return true;
  }

  function shown(said) {   // the home is off the panel again
    clearInterval(showing);
    showing = 0; token = '';
    show.disabled = false; stop.hidden = true;
    status.textContent = said;
  }

  async function showOnMatrix() {
    show.disabled = true;
    try {
      const r = await post('/api/pet/decor/show', { kind, decor: diff() });
      const mine = r.token;
      let left = r.seconds || cat.seconds;
      clearInterval(showing);
      token = mine; stop.hidden = false;
      const tick = async () => {
        if (left <= 0) { shown('Back to the playlist.'); return; }
        status.textContent = `On the Matrix now, for ${left} s more. Nothing is saved.`;
        left -= 1;
        if (left % 2) return;
        // every other second: is it still there? (a Save, another browser or a failed draw ends it early)
        const now = await get(`/api/pet/decor/show?${new URLSearchParams({ token: mine })}`).catch(() => null);
        if (now && !now.on && token === mine) shown(`Back to the playlist early. ${now.error}`);
      };
      tick();
      showing = setInterval(tick, 1000);
    } catch (e) {
      show.disabled = false;
      toast(e.data?.problems?.join(' · ') || e.message, 'error', 6000);
    }
  }

  async function stopShowing() {
    const mine = token;
    if (!mine) return;
    shown('Stopped. Back to the playlist.');
    await api('DELETE', '/api/panel-preview', { token: mine }).catch(() => {});
  }

  save.onclick = async () => {
    const next = savedDecor();
    const mine = diff();
    if (Object.keys(mine).length) next[kind] = mine; else delete next[kind];
    const pet = { ...(S.config.pet || { kind: 'cat' }) };   // (what is saved of the pet; its own card saves the rest)
    if (Object.keys(next).length) pet.decor = next; else delete pet.decor;
    save.disabled = true;
    if (await saveConfig({ pet }, 'Decor')) saved = savedDecor();
    paint();
  };

  const card = h('section', { class: 'card stack decor-card', 'aria-label': 'Decor', id: 'decor' },
    h('div', { class: 'row between wrap gap-s' }, h('h2', { class: 'h2' }, 'Decor'), edited),
    who,
    h('div', { class: 'row gap-s wrap decor-bar' }, reset, h('span', { class: 'grow' }), stop, show),
    status,
    h('div', { class: 'stack gap-s' }, h('h3', { class: 'h3' }, 'Themes'), themes, unused),
    slots,
    h('div', { class: 'row end' }, save));
  card.decor = () => ({ ...savedDecor(), [kind]: diff() });
  card.setKind = setKind;
  card.cycleAt = cycleAt;
  card.dirty = dirty;

  get('/api/pet/decor').then((c) => {
    cat = c;
    if (!cat.order?.length) { card.hidden = true; return; }
    setKind(kind);
  }).catch(() => { card.hidden = true; });   // an older Matrix without the decor art
  return card;
}
