// The Matrix's clock not set yet (bongo/timesync.py): the note on the Now page, with "Set the time from this phone".
// Council 8 Dec 2026 (W2 D): paired phones only (the dashboard is), refused once the internet has set it, and it
// never changes the Matrix's time zone (the phone sends its time, not its zone). Every word it says is in WORDS.
import { post } from './api.js';
import { h, icon, toast } from './ui.js';

export const WORDS = {
  unset: "The Matrix's clock isn't set.",
  why: 'Clocks show --:-- and the panel stays at its night brightness until it is. It sets itself when the Matrix is online, or set it now from this phone.',
  button: (at) => `Set the time from this phone (${at})`,
  done: (at) => `Clock set from a phone: ${at}. It checks itself against the internet when it can.`,
  noButton: 'Clocks show --:-- and the panel stays at its night brightness until it is. It sets itself when the Matrix is online.',
  failed: "Couldn't set the time",
};

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const pad = (n) => String(n).padStart(2, '0');

/** "Mon 8 Dec, 07:41": ``ms`` in the Matrix's time zone (the offset in ``matrixNow``, its "now" with offset), so a
 * wrong date on the phone shows before it is sent; the phone's own zone where the Matrix's isn't known. */
export function when(ms, matrixNow) {
  const m = /([+-])(\d\d):(\d\d)$/.exec(matrixNow || '');
  if (!m) {
    const d = new Date(ms);
    return `${DAYS[d.getDay()]} ${d.getDate()} ${MONTHS[d.getMonth()]}, ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  const d = new Date(ms + (m[1] === '-' ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3])) * 60000);
  return `${DAYS[d.getUTCDay()]} ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** The note for S.state.time (null when the clock is set by the internet, or there's nothing to say). ``matrixNow``:
 * the Matrix's own "now" (S.state.now), for its time zone. */
export function timeNote(time, matrixNow) {
  const hhmm = (d) => when(d.getTime(), matrixNow);
  if (!time || (time.known && time.how !== 'phone')) return null;
  const box = h('div', { class: 'note' + (time.known ? '' : ' trouble'), role: 'status' });
  const done = (ms) => box.replaceChildren(icon('clock'), h('span', null, WORDS.done(hhmm(new Date(ms)))));
  if (time.known) {   // set from a phone: until the internet confirms it
    done(time.phone_at);
    return box;
  }
  if (!time.can_set) {   // (no root here, or it can't tell: nothing a phone can do, so no button)
    box.replaceChildren(icon('warn'), h('span', null, h('strong', null, WORDS.unset), ' ', WORDS.noButton));
    return box;
  }
  const btn = h('button', { class: 'btn', type: 'button', style: 'min-height:44px;margin-top:8px' }, WORDS.button(hhmm(new Date())));
  const tick = setInterval(() => { if (!btn.isConnected) clearInterval(tick); else btn.textContent = WORDS.button(hhmm(new Date())); }, 15000);
  btn.addEventListener('click', async () => {
    btn.disabled = true;
    const ms = Date.now();
    try {
      await post('/api/clock/set', { epoch_ms: ms });
      done(ms);
    } catch (err) {
      btn.disabled = false;
      toast(`${WORDS.failed}: ${err?.message || err}`, 'error', 6000);
    }
  });
  box.replaceChildren(icon('warn'), h('div', { class: 'grow' }, h('p', { class: 'flush' }, h('strong', null, WORDS.unset), ' ', WORDS.why), btn));
  return box;
}
