// An imported module's own page (/m/<id>; bongo/pages.py, docs/MODULES.md "A page on the dashboard"). The module's
// page.html is shown in a frame sealed off from the dashboard: sandbox="allow-scripts" and no same origin, so it runs
// in an origin of its own that matches nothing (it can't read this page, its cookies or storage, or call the Matrix),
// and the Matrix serves it with a CSP that loads nothing and connects nowhere. All it can do is post messages to this
// page, which passes them to its own module, and only its own: the module's id comes from this page's address, never
// from the frame. Messages are taken only from this frame's window (event.source), never by origin (the frame's is
// "null"). Nothing here knows what any module is for.
//
// Between this page and the frame:   frame -> here  {type: 'send', data}
//                                     here -> frame  {type: 'hello', me: {device, name}}  {type: 'message', data}
//                                                    {type: 'slow'} (some of what it sent was dropped: too fast)
//                                                    {type: 'off'} (its module was switched off or removed)
// A browser has one page of a module open at a time: opening it again (a reload, another tab) closes the older one.
import { DEMO, get } from './api.js';
import { h, icon } from './ui.js';
import { href, onLeave } from './app.js';

const MOST_IN = 2048;            // bytes of one message from the page, as JSON (bongo/pages.py MOST_IN)
const RATE = 20;                 // messages a second from this browser (the Matrix's limit; it checks too)
const SANDBOX = 'allow-scripts'; // and nothing else: no same origin, forms, pop-ups, modals or top navigation
const DENY = ['camera', 'microphone', 'geolocation', 'usb', 'serial', 'bluetooth', 'hid', 'payment', 'midi',
  'display-capture', 'clipboard-read', 'clipboard-write', 'fullscreen', 'publickey-credentials-get', 'screen-wake-lock']
  .map((f) => `${f} 'none'`).join('; ');

const bytes = (text) => new TextEncoder().encode(text).length;

export async function render(view, match) {
  const id = match[1];
  view.classList.add('modframe-view');
  const title = h('h1', { class: 'h2 modframe-title' }, 'Loading…');
  const note = h('p', { class: 'muted small flush modframe-note', role: 'status' });
  const back = h('a', { class: 'btn ghost small-btn', href: href('/settings#modules'), 'data-route': '/settings#modules', 'aria-label': 'Back to Settings' }, icon('left'), h('span', null, 'Settings'));
  const bar = h('div', { class: 'modframe-bar row gap-s' }, back, title, note);
  const box = h('div', { class: 'modframe-box' });
  view.append(h('div', { class: 'modframe stack' }, bar, box));
  let info;
  try { info = DEMO ? null : await get(`/api/pages/${encodeURIComponent(id)}`); }
  catch (err) {
    title.textContent = err?.status === 404 ? 'No such page' : err?.status === 409 ? 'This page is refused' : "This page didn't load";
    note.textContent = err?.status === 404 ? "That module isn't installed, or has no page."
      : err?.status === 409 ? refusal(err) : "The Matrix didn't answer just then. Reload to try again.";
    return;
  }
  if (!info) { title.textContent = 'Module pages work on the Matrix itself'; return; }
  title.textContent = info.title;
  document.title = `${info.title} · Bongo Matrix`;
  onLeave(() => { document.title = 'Bongo Matrix'; });
  if (!info.on) { note.textContent = `${info.name} is switched off. Switch it on in Settings › Modules, then open this page again.`; return; }

  const frame = h('iframe', {
    class: 'modframe-frame', title: info.title, sandbox: SANDBOX, allow: DENY, referrerpolicy: 'no-referrer',
    loading: 'eager', src: `/api/pages/${encodeURIComponent(id)}/frame`,
  });
  box.append(frame);
  let page = null, me = null, loaded = 0, ready = false, events = null, ended = false;
  const waiting = [];          // what the module sent before the frame had loaded
  const toFrame = (msg) => {   // '*': the frame's origin is "null" (sandboxed); only ever its own window is posted to
    if (ended) return;
    if (!ready) { if (waiting.length < 64) waiting.push(msg); return; }
    frame.contentWindow?.postMessage(msg, '*');
  };
  // Gone (the tab closed, reloaded or left, or the page ended here): the Matrix is told at once, so the page doesn't
  // linger as open until its connection is found dead
  const gone = () => {
    if (!page) return;
    try {
      fetch(`/api/pages/${encodeURIComponent(id)}/close`, { method: 'POST', keepalive: true, credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ page }) }).catch(() => {});
    } catch { /* (it closes anyway once its connection is found dead) */ }
    page = null;
  };
  const end = (why) => {
    if (ended) return;
    gone();
    ended = true;
    events?.close();
    if (why) note.textContent = why === 'off' ? `${info.name} has been switched off.` : why;
  };
  // The frame's document loads once. A second load is the page going somewhere else (it may navigate itself, though
  // never the dashboard): it is closed, so nothing meant for it goes to another document.
  frame.addEventListener('load', () => {
    loaded += 1;
    if (loaded > 1) { frame.remove(); end('The page tried to leave its box, so it was closed. Reload to open it again.'); return; }
    ready = true;
    if (me) frame.contentWindow?.postMessage({ type: 'hello', me }, '*');
    waiting.splice(0).forEach((m) => frame.contentWindow?.postMessage(m, '*'));
  });

  // -- the module to the page, over one connection of this browser's ------------------------------------------
  events = new EventSource(`/api/pages/${encodeURIComponent(id)}/events`);
  events.onmessage = (e) => {
    let m; try { m = JSON.parse(e.data); } catch { return; }
    if (m.type === 'hello') {
      page = m.page; me = m.me; note.textContent = '';
      if (ready) frame.contentWindow?.postMessage({ type: 'hello', me }, '*');
    } else if (m.type === 'message') toFrame({ type: 'message', data: m.data });
    else if (m.type === 'slow') toFrame({ type: 'slow' });
    else if (m.type === 'off') { toFrame({ type: 'off' }); end('off'); }
    else if (m.type === 'full') { note.textContent = m.text; frame.remove(); end(''); }
    else if (m.type === 'replaced') { frame.remove(); end('This page was opened again in another tab or window, so it was closed here. Reload to use it here.'); }
  };
  events.onerror = () => {
    if (ended) return;
    note.textContent = 'Reconnecting to the Matrix…'; page = null;
    // refused or gone meanwhile (its tick, a rule, the module removed): say why, rather than reconnect for ever
    get(`/api/pages/${encodeURIComponent(id)}`).catch((err) => {
      if (err?.status === 409 || err?.status === 404) { frame.remove(); end(err.status === 409 ? refusal(err) : "That module isn't installed any more."); }
    });
  };
  events.onopen = () => { if (!ended && note.textContent.startsWith('Reconnecting')) note.textContent = ''; };

  // -- the page to its module: only from this frame, small, and not too fast ------------------------------------
  const bucket = { tokens: RATE, at: performance.now(), slow: -1e9 };
  const send = async (data) => {
    if (!page || ended) return;
    let text; try { text = JSON.stringify({ page, data }); } catch { return; }
    if (text === undefined || bytes(JSON.stringify(data) ?? '') > MOST_IN) return;   // (too big: dropped, as the Matrix would)
    const now = performance.now();
    bucket.tokens = Math.min(RATE, bucket.tokens + (now - bucket.at) * RATE / 1000); bucket.at = now;
    if (bucket.tokens < 1) {   // (dropped; told at most once a second, as the Matrix does)
      if (now - bucket.slow >= 1000) { bucket.slow = now; toFrame({ type: 'slow' }); }
      return;
    }
    bucket.tokens -= 1;
    try {
      const r = await fetch(`/api/pages/${encodeURIComponent(id)}/send`, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body: text,
      });
      if (r.status === 410) page = null;   // (its connection was replaced: the next hello gives the new one)
    } catch { /* offline for a moment: the message is lost, as a dropped one would be */ }
  };
  const heard = (e) => {
    if (e.source !== frame.contentWindow || !frame.contentWindow) return;   // only this page's own frame
    const m = e.data;
    if (!m || typeof m !== 'object' || m.type !== 'send' || !('data' in m)) return;
    send(m.data);
  };
  window.addEventListener('message', heard);
  window.addEventListener('pagehide', gone);
  onLeave(() => {
    window.removeEventListener('message', heard); window.removeEventListener('pagehide', gone);
    gone(); ended = true; events?.close(); frame.remove();
  });
}

/** A refused page's reason, as the Matrix gave it ("Its page is refused: its page was never agreed to"). */
function refusal(err) {
  const said = String(err?.message || '').trim();
  return said ? `${said}. Import the module again to review it.` : 'The Matrix refuses this page. Import the module again to review it.';
}
