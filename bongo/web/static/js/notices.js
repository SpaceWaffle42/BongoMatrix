// The resilience notes (bongo/crashloop.py, bongo/health.py) on Now, Settings > Device and Logs.
// The words come from the Matrix (bongo/notices.py, in /api/state as `notices`): none are written here.
import { post } from './api.js';
import { h, icon, toast } from './ui.js';

/** The notes for one page ('now', 'settings' or 'logs'), in the look of the card-nearly-full note. */
export function noticeBoxes(list, where) {
  return (Array.isArray(list) ? list : []).filter((n) => n && Array.isArray(n.where) && n.where.includes(where)).map((n) => {
    const box = h('div', { class: `note${n.kind === 'earlier' ? '' : ' trouble'} notice-${n.kind}`, role: 'status' },
      icon(n.kind === 'earlier' ? 'info' : 'warn'), h('span', { class: 'grow' }, n.text));
    if (n.action) {
      const btn = h('button', { type: 'button', class: 'btn small-btn' }, n.action);
      btn.onclick = async () => {
        btn.disabled = true;
        try { await post('/api/safe-start/leave', {}); toast(n.done || n.action, 'success'); box.remove(); }
        catch (err) { btn.disabled = false; toast(err?.message || n.failed, 'error'); }
      };
      box.append(btn);
    }
    return box;
  });
}
