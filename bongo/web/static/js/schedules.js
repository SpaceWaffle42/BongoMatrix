// Playlists by time of day, and days for each screen (bongo/playlists.py; design: the 20 Nov mockup and its council).
// Settings › Schedules has the two switches (both off to start with). With Playlists by time of day on, the Playlist page
// gets a tab per playlist (each screen is ticked into the ones it plays in: one shared set of screens, in one order),
// and the Now page says which playlist is on, with "Play Evening now". With Days for each screen on, each screen's
// When it plays gets "On these days".
import { get, post } from './api.js';
import { h, icon, toast, fail, toggle, clone } from './ui.js';
import { S, bus, onLeave, go, href, saveConfig, draftChanged } from './app.js';
import { mins } from './times.js';
import { DAYS, DAY_SHORT, DAY_LONG, MAIN, MOST_PLAYLISTS, MOST_NAME, covers, entryPlays, inPlaylist as ticked, scheduled, overlaps,
  daysWords, shortDays, weekdayOf } from './schedulerules.js';

export { shortDays, daysWords };
const COLOURS = ['#E8C35B', '#A78BFA', '#4ADE80', '#F59E7A', '#5ED3E0', '#F472B6', '#C4E35B', '#9FC2FF'];
const MAIN_COLOUR = '#7D8FB3';

// -- the saved settings ----------------------------------------------------------------------------------------
export const switches = () => ({ playlists: false, days: false, keep: MAIN, ...(S.config?.schedules || {}) });
export const playlistsOn = () => switches().playlists === true;
export const daysOn = () => switches().days === true;
export const lists = () => (Array.isArray(S.config?.playlists) ? S.config.playlists : []);
export const colourOf = (id) => (id === MAIN ? MAIN_COLOUR : COLOURS[Math.max(0, lists().findIndex((p) => p.id === id)) % COLOURS.length]);
const nameOf = (id) => (id === MAIN ? 'Main' : lists().find((p) => p.id === id)?.name || 'Main');
const allDay = (p) => p.from === p.to;   // (From the same as Until: all day, on its days)
const whenWords = (p) => `${daysWords(p.days)} · ${allDay(p) ? 'all day' : `${p.from}–${p.to}`}`;
/** The playlists there are (Main and the saved ones). */
const known = () => [MAIN, ...lists().map((p) => p.id)];
/** Is a screen ticked into this playlist? A tick into one that doesn't exist doesn't count; none left: Main. */
export const inPlaylist = (e, id) => ticked(e, id, known());

/** The Matrix's weekday (0 Monday) and minute now, by its own clock. */
export function matrixNow() {
  const iso = S.state?.now || '';
  const m = /T(\d\d):(\d\d)/.exec(iso);
  const at = m ? Number(m[1]) * 60 + Number(m[2]) : new Date().getHours() * 60 + new Date().getMinutes();
  return { day: weekdayOf(iso), m: at };
}
/** Does this screen play now, by its times and (Days for each screen on) its days? */
export function playsNow(e) { const { day, m } = matrixNow(); return entryPlays(e, day, m, daysOn()); }
/** The card tag's words for a screen's days: "Sat, Sun" ('' with the switch off, or every day). */
export const daysTag = (e) => (daysOn() ? shortDays(e.days) : '');

// -- Mon..Sun chips, as an Announcement's "Only on these days" ------------------------------------------------
function dayChips(days, put, label = 'On these days') {
  const set = new Set(days || []);
  const wrap = h('div', { class: 'day-chips', role: 'group', 'aria-label': label });
  const said = h('span', { class: 'tiny muted' });
  const paint = () => {
    wrap.replaceChildren(...DAYS.map((d, k) => h('button', { type: 'button', class: 'chip', 'aria-pressed': String(set.has(d)), 'aria-label': DAY_LONG[k],
      onclick: () => { if (set.has(d)) set.delete(d); else set.add(d); paint(); put(DAYS.filter((x) => set.has(x))); } }, DAY_SHORT[k])),
    ...[['Weekdays', DAYS.slice(0, 5)], ['Weekend', DAYS.slice(5)], ['Every day', []]].map(([l, v]) => h('button', { type: 'button', class: 'chip quick',
      onclick: () => { set.clear(); v.forEach((x) => set.add(x)); paint(); put(DAYS.filter((x) => set.has(x))); } }, l)));
    said.textContent = set.size && set.size < 7 ? `${daysWords([...set])}.` : 'None ticked means every day.';
  };
  paint();
  return h('div', { class: 'field-col' }, h('span', null, label), h('div', { class: 'stack-xs' }, wrap, said));
}

/** The editor's When it plays: "On these days" under the times, with Days for each screen on (else a pointer to it). */
export function daysBox(e, changed) {
  if (!daysOn()) {
    return h('p', { class: 'tiny muted flush days-hint' }, 'Want this screen on some days only? Switch on Days for each screen in ',
      h('a', { href: href('/settings#schedules'), 'data-route': '/settings' }, 'Settings › Schedules'), '.');
  }
  return h('div', { class: 'days-box', id: 'f-days' }, dayChips(e.days, (v) => { e.days = v; changed(); }));
}

// -- Settings › Schedules ----------------------------------------------------------------------------------------
export function schedulesCard() {
  const body = h('div', { class: 'module-list' });
  const card = h('section', { class: 'card stack', id: 'schedules', 'aria-label': 'Schedules' },
    h('div', null, h('h2', { class: 'h2' }, 'Schedules'),
      h('p', { class: 'muted small flush' }, 'Change what plays through the day and the week. Both are off to start with: the Matrix then plays one playlist all day, as it always has. Sleep comes before both.')),
    body);
  const save = (part, what) => saveConfig({ schedules: { ...switches(), ...part } }, what).then((ok) => { paint(); return ok; });
  function paint() {
    const sw = switches(), n = lists().length;
    body.replaceChildren(
      h('div', { class: 'sched-row' }, toggle(sw.playlists, sw.playlists ? 'On' : 'Off', (v) => (v ? switchOn() : askOff()), { showLabel: true }),
        h('div', { class: 'module-text' }, h('span', { class: 'strong' }, 'Playlists by time of day'),
          h('span', { class: 'small muted' }, 'More than one playlist, each with its own days and hours: a Morning one with the weather and the news, an Evening one with the clock. Main plays whenever none of them is on, or when the one that is on has nothing to play.'),
          sw.playlists ? h('a', { href: href('/playlist'), 'data-route': '/playlist', class: 'small' }, `${n + 1} playlist${n ? 's' : ''} · set their days and hours on the Playlist page`)
            : n ? h('span', { class: 'small muted' }, `Off: ${nameOf(sw.keep)} plays all day. ${n} other playlist${n === 1 ? ' is' : 's are'} kept for when this is on again.`) : null)),
      h('div', { class: 'sched-row' }, toggle(sw.days, sw.days ? 'On' : 'Off', async (v) => {
        if (await save({ days: v }, 'Schedules')) toast(v ? "Days for each screen: on. Set them in each screen's When it plays." : 'Days for each screen: off. Days are kept, but ignored, until you switch this back on.');
      }),
        h('div', { class: 'module-text' }, h('span', { class: 'strong' }, 'Days for each screen'),
          h('span', { class: 'small muted' }, "Each screen can be set to some days of the week, beside the times of day it has now: a bin-day reminder only on Sunday evenings, the news only on weekdays. Off: the days are hidden and ignored (but kept), and each screen's times of day work as they always have."))));
  }
  async function switchOn() {
    if (await save({ playlists: true }, 'Schedules')) {
      toast(lists().length ? 'Playlists by time of day: on. Your playlists and their hours are back as they were.' : 'Your playlist is now Main. Add a playlist for the mornings, evenings or weekends on the Playlist page.');
    }
  }
  function askOff() {
    if (!lists().length) { save({ playlists: false, keep: MAIN }, 'Schedules'); return; }
    let chosen = MAIN;
    const dlg = h('dialog', { class: 'dialog' });
    const option = (id) => h('label', null, h('input', { type: 'radio', name: 'keep', value: id, checked: id === MAIN, onchange: () => { chosen = id; } }),
      h('span', { class: 'pl-swatch', style: `background:${colourOf(id)}` }), h('span', { class: 'grow' }, h('span', { class: 'strong' }, nameOf(id)),
        h('span', { class: 'muted small' }, ((n) => ` · ${n} screen${n === 1 ? '' : 's'}`)((S.config.playlist || []).filter((e) => inPlaylist(e, id)).length))));
    dlg.append(h('form', { method: 'dialog', class: 'stack' },
      h('h2', { class: 'h2' }, 'Back to one playlist?'),
      h('p', { class: 'small soft flush' }, 'The Matrix will play one playlist all day, as before. Which one?'),
      h('div', { class: 'radio-list' }, [MAIN, ...lists().map((p) => p.id)].map(option)),
      h('p', { class: 'tiny muted flush' }, "The others, and every playlist's days and hours, are kept for when you switch this back on. Screens ticked only into the other playlists pause while this is off."),
      h('div', { class: 'row end gap-s' }, h('button', { class: 'btn ghost', value: 'cancel' }, 'Cancel'), h('button', { class: 'btn primary', value: 'ok' }, 'Switch off'))));
    dlg.addEventListener('close', async () => {
      dlg.remove();
      if (dlg.returnValue === 'ok' && await save({ playlists: false, keep: chosen }, 'Schedules')) toast(`One playlist again: ${nameOf(chosen)} plays all day.`);
      else paint();
    });
    document.body.append(dlg);
    dlg.showModal();
  }
  paint();
  return card;
}

// -- what's on now (GET /api/playlists/now) ------------------------------------------------------------------
let NOW = null;
async function fetchNow() {
  try { NOW = await get('/api/playlists/now'); } catch { NOW = null; }
  bus.dispatchEvent(new Event('playlists-now'));
  return NOW;
}
async function playNow(id) {
  try {
    NOW = await post('/api/playlists/play-now', { playlist: id });
    S.config.play_now = NOW.play_now ? { playlist: NOW.play_now.playlist, until: NOW.play_now.until } : undefined;
    toast(id ? `${nameOf(id)} is playing now${NOW.play_now ? `, until ${NOW.play_now.until_clock}` : ''}.` : 'Back to the schedule.', 'success');
  } catch (err) { fail("Couldn't change the playlist")(err); }
  bus.dispatchEvent(new Event('playlists-now'));
}
/** Keep NOW fresh while a page shows it: now, and every 30 s (the player's own choice comes each second with the state). */
function watchNow(paint) {
  const on = (ev) => paint(ev);
  bus.addEventListener('playlists-now', on);
  bus.addEventListener('state', on);
  const timer = setInterval(fetchNow, 30000);
  onLeave(() => { clearInterval(timer); bus.removeEventListener('playlists-now', on); bus.removeEventListener('state', on); });
  fetchNow();
}
const dayWord = (d) => (d ? ` ${DAY_SHORT[DAYS.indexOf(d)]}` : '');
/** "until 17:00, then Evening"; the sleep hours when they start first: "until 23:00, then Sleep". */
const nextWords = (n) => (n?.sleep_first ? `until ${n.sleep_first.clock}${dayWord(n.sleep_first.day)}, then Sleep`
  : n?.next_change ? `until ${n.next_change.clock}${dayWord(n.next_change.day)}, then ${nameOf(n.next_change.playlist)}` : 'all week');

/** The Now page's "Playlist now" card: which playlist is on, until when, and "Play Evening now" for the next one. */
export function nowCard() {
  const card = h('section', { class: 'card stack', 'aria-label': 'Playlist now', hidden: true });
  function paint() {
    card.hidden = !playlistsOn() || !NOW;
    if (card.hidden) return;
    const live = S.state?.live || {}, chosen = live.playlist;
    const asleep = !!live.asleep;
    const on = chosen?.playlist || NOW.wanted, hand = NOW.play_now;
    const next = NOW.next_change?.playlist;
    const fell = chosen?.fell_back ? `${nameOf(chosen.wanted)} is on now, but none of its screens plays at this time, so Main plays instead.` : '';
    card.replaceChildren(...[
      h('div', { class: 'row between' }, h('h2', { class: 'h2' }, 'Playlist now'), h('a', { href: href('/playlist'), 'data-route': '/playlist', class: 'small' }, 'Playlists')),
      h('div', { class: 'nowpl' }, h('span', { class: 'pl-swatch', style: `background:${asleep ? '#6B7280' : colourOf(on)}` }),
        h('div', { class: 'stack-xs grow' }, h('span', { class: 'strong' }, asleep ? 'Sleep hours' : nameOf(on)),
          h('span', { class: 'small soft' }, hand ? `played by hand until ${hand.until_clock}, then the schedule` : nextWords(NOW)))),
      fell ? h('p', { class: 'small muted flush', role: 'status' }, fell) : null,
      on === MAIN && !fell && !asleep ? h('p', { class: 'small muted flush' }, 'Main plays whenever no other playlist is on.') : null,
      h('div', { class: 'row gap-s wrap' },
        hand ? h('button', { type: 'button', class: 'btn', onclick: () => playNow(null) }, 'Back to the schedule') : null,
        !hand && next && next !== on && !NOW.sleep_first ? h('button', { type: 'button', class: 'btn', onclick: () => playNow(next) }, icon('play'), `Play ${nameOf(next)} now`) : null)].filter(Boolean));   // (replaceChildren would write out a null)
  }
  watchNow(paint);
  return card;
}

// -- the Playlist page: a tab per playlist, its days and hours, and ticks on the cards -----------------------------
let SEL = MAIN;
export const selected = () => (playlistsOn() && (SEL === MAIN || lists().some((p) => p.id === SEL)) ? SEL : MAIN);

/** The tabs and the selected playlist's days and hours (``repaint``: the cards show the ticks for it). */
export function playlistPanel(repaint) {
  const el = h('div', { class: 'stack pls-panel' });
  const choose = (id) => { SEL = id; paint(); repaint(); };
  let shown = '';
  /** ``ev``: a state, draft or playlists-now event. Only then is it drawn again if anything it shows has changed, and
   *  never under hours being typed in (the state comes every second). */
  function paint(ev) {
    const sel = selected(), live = S.state?.live || {};
    const onNow = live.asleep ? null : live.playlist?.playlist || NOW?.wanted;
    const key = JSON.stringify([playlistsOn(), sel, lists(), onNow, NOW?.wanted, NOW?.play_now, S.config?.sleep]);
    const editing = el.querySelector('[data-dirty="1"]') || (el.contains(document.activeElement) && document.activeElement.matches('input'));
    if (ev && (key === shown || editing)) return;
    shown = key;
    el.hidden = !playlistsOn();
    if (el.hidden) { el.replaceChildren(); return; }
    const tab = (id) => {
      const p = lists().find((x) => x.id === id);
      return h('button', { type: 'button', class: 'pls-tab', 'aria-pressed': String(id === sel), onclick: () => choose(id) },
        h('span', { class: 'pl-swatch', style: `background:${colourOf(id)}` }),
        h('span', { class: 'when-text' }, h('span', { class: 'strong' }, nameOf(id)), h('small', null, p ? whenWords(p) : 'whenever no other is on')),
        onNow === id ? h('span', { class: 'live' }, 'ON NOW') : null);
    };
    const ov = overlaps(lists());
    el.replaceChildren(...[
      h('div', { class: 'stack-s' },
        h('div', { class: 'pls-tabs', role: 'group', 'aria-label': 'Playlists' }, ...lists().map((p) => tab(p.id)), tab(MAIN),
          lists().length < MOST_PLAYLISTS ? h('button', { type: 'button', class: 'btn', onclick: () => addPlaylist(choose) }, icon('plus'), 'Add playlist') : null),
        h('p', { class: 'tiny muted flush' }, 'Tick each screen into the playlists it plays in; they all keep the one order below. When two overlap, the shorter (more specific) one plays. Main plays whenever none of the others is on.')),
      windowEditor(sel, choose),
      ...ov.map((o) => h('p', { class: 'gap-note' }, icon('warn'), h('span', null,
        `${nameOf(o.a)} and ${nameOf(o.b)} overlap ${daysWords(o.days) === 'Every day' ? 'every day' : `on ${daysWords(o.days)}`}. ${nameOf(o.wins)} plays then, as it's the more specific one.`)))].filter(Boolean));
  }
  watchNow(paint);
  bus.addEventListener('draft', paint);
  onLeave(() => bus.removeEventListener('draft', paint));
  paint();
  return { el, paint };
}

/** A playlist's name, days and hours (saved on their own, with Save); Main has none: it fills the gaps. */
function windowEditor(id, choose) {
  const hand = NOW?.play_now;
  const playBtn = (pid) => (NOW && NOW.wanted !== pid && !(S.state?.live?.asleep)
    ? h('button', { type: 'button', class: 'btn small-btn', onclick: () => playNow(pid) }, icon('play'), `Play ${nameOf(pid)} now`) : null);
  const back = hand ? h('button', { type: 'button', class: 'btn small-btn', onclick: () => playNow(null) }, `Back to the schedule (${nameOf(hand.playlist)} until ${hand.until_clock})`) : null;
  if (id === MAIN) {
    return h('div', { class: 'pl-window stack-s' },
      h('div', { class: 'row between wrap' }, h('div', { class: 'row gap-s' }, h('span', { class: 'pl-swatch', style: `background:${MAIN_COLOUR}` }), h('span', { class: 'strong' }, 'Main')),
        h('div', { class: 'row gap-xs wrap' }, back, playBtn(MAIN))),
      h('p', { class: 'small soft flush' }, 'Plays whenever no other playlist is on, so the panel is never blank between them; and when the one that is on has nothing to play. This was your one playlist before playlists by time of day were switched on.'));
  }
  const all = clone(lists()), k = all.findIndex((p) => p.id === id), p = all[k];
  const nameIn = h('input', { class: 'input', value: p.name, maxlength: MOST_NAME, id: 'pw-name' });
  const from = h('input', { class: 'input time', type: 'time', value: p.from, id: 'pw-from', required: true });
  const to = h('input', { class: 'input time', type: 'time', value: p.to, id: 'pw-to', required: true });
  const says = h('p', { class: 'soft flush small', 'aria-live': 'polite' });
  const sleepNote = h('p', { class: 'small sleep-note flush', hidden: true });
  const saveBtn = h('button', { type: 'button', class: 'btn primary small-btn', disabled: true }, 'Save');
  const dirty = () => { saveBtn.disabled = JSON.stringify(all) === JSON.stringify(lists()); saveBtn.dataset.dirty = saveBtn.disabled ? '' : '1'; summary(); };
  function summary() {
    const ok = Number.isFinite(mins(p.from)) && Number.isFinite(mins(p.to));
    const when = daysWords(p.days) === 'Every day' ? 'every day' : `on ${daysWords(p.days)}`;
    says.textContent = !ok ? 'Pick both times.' : allDay(p) ? `${p.name} plays all day, ${when} (From and Until are the same time).`
      : `${p.name} plays ${p.from}–${p.to}${mins(p.from) > mins(p.to) ? ' (overnight)' : ''}, ${when}. Moving From moves Until with it, keeping the length.`;
    const sl = S.config?.sleep, sleepy = sl && sl.enabled !== false && Number.isFinite(mins(sl.from)) && ok
      && [...Array(7).keys()].some((d) => [...Array(288).keys()].some((s) => covers(p.days, p.from, p.to, d, s * 5) && covers([], sl.from, sl.to, d, s * 5)));
    sleepNote.hidden = !sleepy;
    sleepNote.replaceChildren(icon('moon'), sleepy ? `The Matrix is asleep ${sl.from}–${sl.to}, so ${p.name} won't play then.` : '');
  }
  nameIn.addEventListener('input', () => { p.name = nameIn.value.trim() || p.name; dirty(); });
  from.addEventListener('input', () => {
    if (!from.value) return;
    const len = ((mins(p.to) - mins(p.from)) % 1440 + 1440) % 1440;   // (on purpose, as a screen's times: the length stays; all day stays all day)
    p.from = from.value; const t = (mins(from.value) + len) % 1440; p.to = `${String(Math.floor(t / 60)).padStart(2, '0')}:${String(t % 60).padStart(2, '0')}`; to.value = p.to; dirty();
  });
  to.addEventListener('input', () => { if (to.value) { p.to = to.value; dirty(); } });
  saveBtn.addEventListener('click', async () => {
    if (!Number.isFinite(mins(p.from)) || !Number.isFinite(mins(p.to))) { toast('Pick both times first', 'error'); return; }
    if (await saveConfig({ playlists: all }, 'Playlist hours')) choose(id);
  });
  const move = async (dir) => { const b = k + dir; [all[k], all[b]] = [all[b], all[k]]; if (await saveConfig({ playlists: all }, 'Playlist order')) choose(id); };
  const remove = async () => {
    const n = (S.draft || []).filter((e) => (e.playlists || []).includes(id)).length;
    if (!confirm(`Delete the ${p.name} playlist? Main plays at its times instead. Its screens stay in the playlist${n ? `: the ${n} ticked into it are unticked from it for you (Apply to Matrix keeps that)` : ''}.`)) return;
    const rest = lists().filter((x) => x.id !== id);
    const part = { playlists: rest };
    if (switches().keep === id) part.schedules = { ...switches(), keep: MAIN };
    if (await saveConfig(part, 'Playlists')) {
      for (const e of S.draft || []) if (e.playlists) { e.playlists = e.playlists.filter((x) => x !== id); if (!e.playlists.length) e.playlists = [MAIN]; }
      draftChanged(); choose(MAIN);
    }
  };
  summary();
  return h('div', { class: 'pl-window stack' },
    h('div', { class: 'row between wrap' },
      h('div', { class: 'row gap-s' }, h('span', { class: 'pl-swatch', style: `background:${colourOf(id)}` }), h('span', { class: 'strong' }, `When ${p.name} plays`)),
      h('div', { class: 'row gap-xs wrap' }, back, playBtn(id),
        h('button', { type: 'button', class: 'btn small-btn', disabled: k === 0, onclick: () => move(-1), 'aria-label': 'Move left' }, icon('left')),
        h('button', { type: 'button', class: 'btn small-btn', disabled: k === all.length - 1, onclick: () => move(1), 'aria-label': 'Move right' }, icon('right')),
        h('button', { type: 'button', class: 'btn small-btn danger-btn', onclick: remove }, icon('trash'), 'Delete'))),
    h('div', { class: 'grid-3' },
      h('label', { class: 'field-col', for: 'pw-name' }, 'Name', nameIn),
      h('label', { class: 'field-col', for: 'pw-from' }, 'From', from),
      h('label', { class: 'field-col', for: 'pw-to' }, 'Until', to)),
    dayChips(p.days, (v) => { if (v.length) p.days = v; else delete p.days; dirty(); }),
    says, sleepNote, h('div', { class: 'row end' }, saveBtn));
}

function addPlaylist(choose) {
  const dlg = h('dialog', { class: 'dialog' });
  const name = h('input', { class: 'input', id: 'np-name', value: 'Evening', maxlength: MOST_NAME });
  const from = h('input', { class: 'input time', type: 'time', value: '17:00', id: 'np-from' });
  const to = h('input', { class: 'input time', type: 'time', value: '22:00', id: 'np-to' });
  const start = h('select', { class: 'input', id: 'np-start' }, h('option', { value: '' }, 'No screens yet'),
    [MAIN, ...lists().map((p) => p.id)].map((id) => h('option', { value: id }, `The screens of ${nameOf(id)}`)));
  let days = [];
  dlg.append(h('form', { method: 'dialog', class: 'stack' },
    h('h2', { class: 'h2' }, 'Add a playlist'),
    h('label', { class: 'field-col', for: 'np-name' }, 'Name', name),
    h('div', { class: 'grid-2' }, h('label', { class: 'field-col', for: 'np-from' }, 'From', from), h('label', { class: 'field-col', for: 'np-to' }, 'Until', to)),
    dayChips([], (v) => { days = v; }),
    h('label', { class: 'field-col', for: 'np-start' }, 'Tick in', start),
    h('div', { class: 'row end gap-s' }, h('button', { class: 'btn ghost', value: 'cancel' }, 'Cancel'), h('button', { class: 'btn primary', value: 'ok' }, 'Add playlist'))));
  dlg.addEventListener('close', async () => {
    dlg.remove();
    if (dlg.returnValue !== 'ok') return;
    if (!Number.isFinite(mins(from.value)) || !Number.isFinite(mins(to.value))) { toast('Pick both times', 'error'); return; }   // (the same: all day)
    const label = name.value.trim().slice(0, MOST_NAME) || 'Playlist';
    const base = label.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 20) || 'list';
    let id = base === MAIN ? 'main-2' : base, n = 2;
    while (id === MAIN || lists().some((p) => p.id === id)) id = `${base}-${n++}`;
    const p = { id, name: label, from: from.value, to: to.value, ...(days.length ? { days } : {}) };
    if (await saveConfig({ playlists: [...lists(), p] }, 'Playlists')) {
      if (start.value) {
        for (const e of S.draft || []) {
          if (!inPlaylist(e, start.value)) continue;
          const real = (e.playlists || []).filter((x) => known().includes(x));
          e.playlists = [...new Set([...(real.length ? real : [MAIN]), id])];
        }
        draftChanged();
        toast(`Added ${label}. Its screens are ticked in the draft: Apply to Matrix to keep them.`);
      } else toast(`Added ${label}. Tick the screens it plays, then Apply to Matrix.`);
      choose(id);
    }
  });
  document.body.append(dlg);
  dlg.showModal();
}

/** A playlist card's tick for the playlist chosen in the tabs (null with Playlists by time of day off). */
export function tickFor(e) {
  if (!playlistsOn()) return null;
  const id = selected(), on = inPlaylist(e, id);
  return h('label', { class: `pl-tick${on ? ' on' : ''}` },
    h('input', { type: 'checkbox', class: 'check', checked: on, onchange: (ev) => {
      const real = (e.playlists || []).filter((x) => known().includes(x)), have = real.length ? real : [MAIN];
      const next = ev.target.checked ? [...new Set([...have, id])] : have.filter((x) => x !== id);
      if (!next.length) { ev.target.checked = true; toast('A screen plays in at least one playlist: switch it off (In rotation) instead.', 'error'); return; }
      e.playlists = next; draftChanged();
    } }), `In ${nameOf(id)}`);
}
/** Whether a card is out of the playlist chosen in the tabs (shown dimmed). */
export const outOfSelected = (e) => playlistsOn() && !inPlaylist(e, selected());
export { scheduled, go };
