// Playlists by time of day and days for each screen: the same rules as the player's (bongo/playlists.py). Both are
// checked against tests/fixtures/schedules.json. No page parts here, so node can load it (tests/test_schedules_ui.py).

export const DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
export const DAY_SHORT = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
export const DAY_LONG = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
export const MAIN = 'main';
export const MOST_PLAYLISTS = 8;
export const MOST_NAME = 24;
const DAY = 1440;
const CLOCK = /^([01]\d|2[0-3]):([0-5]\d)$/;
export const mins = (t) => { const m = CLOCK.exec(t || ''); return m ? Number(m[1]) * 60 + Number(m[2]) : NaN; };

/** Is ``weekday`` (0 Monday) one of ``days`` (none: every day)? */
export const dayOk = (days, weekday) => !days || !days.length || days.includes(DAYS[((weekday % 7) + 7) % 7]);

/** Is minute ``m`` of ``weekday`` inside from-to (past midnight when from is after to) on one of ``days``? A time past
 *  midnight counts from the day it starts: Friday 22:00-02:00 is on at 01:00 on Saturday. */
export function covers(days, from, to, weekday, m) {
  const a = mins(from), b = mins(to);
  if (!Number.isFinite(a) || !Number.isFinite(b)) return false;
  if (a === b) return dayOk(days, weekday);
  if (a < b) return m >= a && m < b && dayOk(days, weekday);
  return (m >= a && dayOk(days, weekday)) || (m < b && dayOk(days, weekday - 1));
}

/** How much of the week a window covers: fewer minutes is "more specific", and wins an overlap. */
export function weekMinutes(days, from, to) {
  const length = ((mins(to) - mins(from)) % DAY + DAY) % DAY || DAY;
  return length * (days && days.length ? new Set(days).size : 7);
}

/** Does a screen play at minute ``m`` of ``weekday``, by its times and (with Days for each screen on) its days? */
export function entryPlays(e, weekday, m, daysOn) {
  const days = daysOn ? e.days || [] : [];
  const times = (e.times || []).filter((t) => Number.isFinite(mins(t.from)) && Number.isFinite(mins(t.to)));   // (from == to: all day, as covers)
  if (!times.length) return dayOk(days, weekday);
  return times.some((t) => covers(days, t.from, t.to, weekday, m));
}

/** Is a screen ticked into this playlist? Left out, it is in Main only. ``known``: the playlists there are; a tick into
 *  any other (deleted, or from another Matrix's backup) doesn't count, and a screen left with none is in Main. */
export function inPlaylist(e, id, known = null) {
  const ticked = (e.playlists || []).filter((p) => !known || known.includes(p));
  return (ticked.length ? ticked : [MAIN]).includes(id);
}

/** The playlist the days and hours choose (sleep aside): the most specific one on, a tie going to the one further left;
 *  else Main. ``on`` false: the one kept on all day. */
export function scheduled(lists, weekday, m, { on = true, keep = MAIN } = {}) {
  if (!on) return (lists || []).some((p) => p.id === keep) ? keep : MAIN;
  let best = null;
  (lists || []).forEach((p, k) => {
    if (!covers(p.days || [], p.from, p.to, weekday, m)) return;
    const key = [weekMinutes(p.days || [], p.from, p.to), k];
    if (!best || key[0] < best.key[0] || (key[0] === best.key[0] && key[1] < best.key[1])) best = { key, id: p.id };
  });
  return best ? best.id : MAIN;
}

/** What plays: the chosen playlist, or Main if the chosen one has nothing that plays now. */
export function pick(lists, entries, weekday, m, { on = true, keep = MAIN, daysOn = false, hand = null } = {}) {
  const wanted = hand || scheduled(lists, weekday, m, { on, keep });
  const known = [MAIN, ...(lists || []).map((p) => p.id)];
  const plays = (id) => entries.some((e) => e.enabled !== false && inPlaylist(e, id, known) && entryPlays(e, weekday, m, daysOn));
  const fell = wanted !== MAIN && !plays(wanted);
  return { playlist: fell ? MAIN : wanted, wanted, fellBack: fell };
}

/** Which playlists overlap (sleep hours left out), and which plays then: [{a, b, days, wins}]. */
export function overlaps(lists, asleep = () => false) {
  const out = [];
  for (let i = 0; i < lists.length; i++) for (let j = i + 1; j < lists.length; j++) {
    const a = lists[i], b = lists[j], days = new Set();
    for (let d = 0; d < 7; d++) for (let m = 0; m < DAY; m += 5) {
      if (!asleep(d, m) && covers(a.days || [], a.from, a.to, d, m) && covers(b.days || [], b.from, b.to, d, m)) days.add(d);
    }
    if (days.size) out.push({ a: a.id, b: b.id, days: DAYS.filter((x, k) => days.has(k)), wins: scheduled([a, b], [...days][0], firstShared(a, b, [...days][0])) });
  }
  return out;
}
function firstShared(a, b, d) {
  for (let m = 0; m < DAY; m += 5) if (covers(a.days || [], a.from, a.to, d, m) && covers(b.days || [], b.from, b.to, d, m)) return m;
  return 0;
}

/** "Weekdays", "Weekends", "Every day", "Sundays", "Mon, Wed and Fri", "Mon–Thu". */
export function daysWords(days) {
  if (!days || !days.length || new Set(days).size === 7) return 'Every day';
  const sorted = DAYS.filter((d) => days.includes(d));
  const is = (list) => sorted.length === list.length && list.every((d) => sorted.includes(d));
  if (is(DAYS.slice(0, 5))) return 'Weekdays';
  if (is(DAYS.slice(5))) return 'Weekends';
  if (sorted.length === 1) return `${DAY_LONG[DAYS.indexOf(sorted[0])]}s`;
  const idx = sorted.map((d) => DAYS.indexOf(d)), parts = [];
  for (let i = 0; i < idx.length;) {
    let j = i;
    while (j + 1 < idx.length && idx[j + 1] === idx[j] + 1) j += 1;
    if (j - i >= 2) parts.push(`${DAY_SHORT[idx[i]]}–${DAY_SHORT[idx[j]]}`);
    else parts.push(...idx.slice(i, j + 1).map((k) => DAY_SHORT[k]));
    i = j + 1;
  }
  return parts.length > 1 ? `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}` : parts[0];
}
/** A short form for a card's tag: "Mon–Fri", "Sat, Sun", "Sun" ('' for every day). */
export function shortDays(days) {
  if (!days || !days.length || new Set(days).size === 7) return '';
  const sorted = DAYS.filter((d) => days.includes(d));
  if (sorted.length === 1) return DAY_SHORT[DAYS.indexOf(sorted[0])];
  const w = daysWords(days);
  return w === 'Weekdays' ? 'Mon–Fri' : w === 'Weekends' ? 'Sat, Sun' : w.replace(' and ', ', ');
}

/** What GET /api/playlists/now would say at ``at`` (a Date), for the dashboard's demo (js/demo.js), which has no Matrix and
 *  goes by the phone's own clock. ``hand``: its "Play ... now" ({playlist, until, until_clock}). ``change``: the Date of
 *  the next scheduled change, for the demo's own Play now. */
export function demoNow(config, at, hand = null) {
  const sw = config.schedules || {}, lists = Array.isArray(config.playlists) ? config.playlists : [], on = sw.playlists === true;
  const when = (t) => [(t.getDay() + 6) % 7, t.getHours() * 60 + t.getMinutes()];
  const pickAt = (t) => scheduled(lists, ...when(t), { on, keep: sw.keep || MAIN });
  const was = pickAt(at), start = new Date(at.getTime());
  start.setSeconds(0, 0);
  let change = null;
  for (let k = 1; on && lists.length && !change && k <= 8 * DAY; k++) {
    const t = new Date(start.getTime() + k * 60000);
    if (pickAt(t) !== was) change = t;
  }
  const clock = (t) => `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
  const day = (t) => (t.toDateString() !== at.toDateString() ? DAYS[(t.getDay() + 6) % 7] : null);
  const held = on && hand && new Date(hand.until) > at ? hand : null;
  return { on, days: sw.days === true, keep: sw.keep || MAIN, names: { main: 'Main', ...Object.fromEntries(lists.map((p) => [p.id, p.name])) },
    scheduled: was, wanted: held ? held.playlist : was, playing: null, play_now: held, sleep_first: null, change,
    next_change: change && { at: change.toISOString(), clock: clock(change), playlist: pickAt(change), day: day(change) } };
}

/** The weekday (0 Monday) of an ISO time as it is written (the Matrix's own date): "2026-12-03T17:00..." is a Thursday. */
export function weekdayOf(iso) {
  const m = /^(\d{4})-(\d\d)-(\d\d)/.exec(iso || '');
  if (!m) return (new Date().getDay() + 6) % 7;
  return (new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]))).getUTCDay() + 6) % 7;
}
