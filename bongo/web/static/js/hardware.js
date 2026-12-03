// Hardware for imported modules (hardware-scoping.md, sections 6 and 7; the mockups Billy approved on 2 Dec 2026):
// Settings > Device > Hardware, the hardware part of an imported module's own card, and what the import review adds
// for a module that asks for hardware (the second tick for direct access). Experimental, untested on real hardware,
// and off by default. Nothing here touches a device: the Matrix says what there is (/api/hardware).
import { get, post, put, del } from './api.js';
import { h, icon, toggle, toast } from './ui.js';
import { S, saveConfig, href, onLeave } from './app.js';

export const EXPERIMENTAL = 'Experimental, untested on real hardware';
const NONE = 'Not connected';
const code = (a) => parseInt(String(a), 16);
const isEeprom = (a) => code(a) >= 0x50 && code(a) <= 0x57;
const isPower = (a) => [0x36, 0x6A, 0x6B].includes(code(a));
const many = (n, one, more) => `${n} ${n === 1 ? one : more}`;
const pinText = (p, header, short = false) => `GPIO ${p}${header ? ` · ${short ? '' : 'header '}pin ${header}` : ''}`;
const heading = (text) => h('h4', { class: 'hw-head4' }, text);
const logsLink = (text) => h('a', { href: href('/logs'), 'data-route': '/logs' }, text);
/** A device's label inside a sentence: "the soil sensor (STEMMA)", but "the CO2 sensor" and "the EEPROM" as written. */
export const inSentence = (label) => (/^[A-Z][a-z]/.test(label) ? label.charAt(0).toLowerCase() + label.slice(1) : label);

/** An address with a risk (hardware-scoping.md, section 6): what it usually is, then what it can do. ``label``: the
 *  device the owner gave it to ("Keep it only if this really is your soil sensor"). ``text``: the Matrix's own words. */
export function addressWarning(address, text, label = null) {
  const lead = isEeprom(address) ? `${address} is where memory chips (EEPROMs) usually are.`
    : isPower(address) ? `${address} is often a power or charging chip.` : `${address}:`;
  const rest = isEeprom(address) ? 'It can overwrite the data stored on this chip.'
    : isPower(address) ? 'Changing its settings can affect what it powers.' : text;
  return h('div', { class: 'hw-warn', role: 'note' }, h('strong', null, lead), ` ${rest}`,
    label ? ` Keep it only if this really is your ${inSentence(label)}.` : '');
}

/** "Test the button" (the box and a module's card): the next press within 20 s is caught by the Matrix, not passed to
 *  the module, and said here: "Press it now…", then "Pressed: it works" (or that none came). */
export function testButton(moduleId, name) {
  const said = h('span', { role: 'status', class: 'tiny muted' });
  let timer = null, gone = false;
  const b = h('button', { type: 'button', class: 'btn small-btn' }, 'Test the button');
  const say = (text, cls = 'tiny muted') => { said.className = cls; said.textContent = text; };
  b.onclick = async () => {
    clearTimeout(timer);
    try {
      const got = await post('/api/hardware/test-button', { module: moduleId, name });
      say('Press it now…');
      const until = Date.now() + (got.seconds || 20) * 1000 + 2000;
      const look = async () => {
        if (gone || !said.isConnected) return;
        let state = 'waiting';
        try { state = (await get(`/api/hardware/test-button?module=${encodeURIComponent(moduleId)}&name=${encodeURIComponent(name)}`)).state; } catch { /* the next look */ }
        if (state === 'pressed') return say('Pressed: it works', 'tiny hw-ok');
        if (state === 'over' || Date.now() > until) return say('No press came. Check the wiring with the power off: the button goes between its pin and ground.', 'tiny warn');
        timer = setTimeout(look, 500);
      };
      timer = setTimeout(look, 500);
    } catch (e) { say(e.message, 'tiny warn'); }
  };
  onLeave(() => { gone = true; clearTimeout(timer); });
  return h('span', { class: 'row gap-s wrap hw-test' }, b, said);
}

/** What a module was given, in words: "GPIO 19 and 0x36", or with ``named`` "GPIO 25 (Swap button) and 0x62 (direct)". */
export function givenText(given, named = false) {
  const one = (a) => ('pin' in a ? `GPIO ${a.pin}` : a.address) + (!named ? '' : a.kind === 'button' ? ` (${a.label})` : a.kind === 'gpio_in' ? ` (${a.label}, direct)` : ' (direct)');
  const all = given.map(one);
  return all.length > 1 ? `${all.slice(0, -1).join(', ')} and ${all[all.length - 1]}` : all[0] || '';
}

// -- Settings > Device > Hardware ------------------------------------------------------------------------------------
/** The Hardware box in the Device card: the switch, then (on) the pins, I2C and what is given to modules. */
export function hardwareBox() {
  const box = h('div', { class: 'hw-box stack-s', id: 'hardware', role: 'group', 'aria-labelledby': 'hw-title' });
  let data = null, failed = false, busy = false, scanning = false;
  let setting = null, editing = null;   // the address being set up as a sensor; "rename:<id>" or "remove:<id>"
  const on = () => (data ? data.enabled : S.config.hardware?.enabled === true);

  const sw = () => {
    const b = toggle(on(), on() ? 'On' : 'Off', async (next) => {
      if (busy) { b.setAttribute('aria-pressed', String(!next)); return; }
      busy = true;
      const saved = await saveConfig({ hardware: { enabled: next } }, next ? 'Hardware on' : 'Hardware off');
      busy = false;
      if (!saved) { b.setAttribute('aria-pressed', String(!next)); return; }
      await load();
      told();   // (the modules' cards and rows say "Hardware is off" no longer, or again)
      box.querySelector('.switch')?.focus();
    });
    b.setAttribute('aria-label', 'Hardware');
    return b;
  };

  const offLine = () => {
    const n = data?.asking || 0;
    return h('p', { class: 'muted tiny flush' }, 'Off: nothing runs.', n ? ` ${many(n, 'module asks', 'modules ask')} for hardware; `
      + `${n === 1 ? 'it keeps' : 'they keep'} running without it, and ${n === 1 ? 'its' : 'their'} pins and addresses are kept for when you switch it on.` : '');
  };

  const gpioPart = () => {
    const g = data.gpio, p = data.panel || {};
    if (!g.available) {
      const known = ['adafruit-hat', 'adafruit-hat-pwm'].includes(p.mapping);
      return h('div', { class: 'hw-callout amber' }, h('strong', null, "GPIO isn't available with this panel's wiring"),
        h('span', null, known ? `${why(g.reason)} I2C still works.`
          : `This panel's wiring is set to “${p.mapping || 'not set'}”. Pins are only offered with adafruit-hat or adafruit-hat-pwm, where it's known which pins the panel uses. I2C still works.`));
    }
    const rows = g.pins.map((pin) => h('div', { class: 'fact-row' },
      h('span', null, h('span', { class: 'mono' }, `GPIO ${pin.gpio}`), pin.header ? ` · header pin ${pin.header}` : ''),
      pin.given ? h('span', { class: 'muted hw-right' }, `${pin.given.label} · ${pin.given.module_name}`) : h('span', { class: 'hw-free' }, 'Free')));
    const jumper = p.mapping === 'adafruit-hat-pwm' ? 'the GPIO4–GPIO18 jumper' : 'GPIO4 or GPIO18 (kept for the HAT)';
    return h('div', { class: 'stack-s' }, heading('Pins you can use'), h('div', { class: 'fact-list' }, rows),
      h('p', { class: 'muted tiny flush' }, `Panel wiring: ${p.mapping}, ${p.rows} rows. Every other pin drives the panel or ${jumper}, so it is never offered. `
        + (g.spi === 'off' ? 'GPIO 7–11 are offered too: SPI is off on this Matrix.' : 'GPIO 7–11 are offered as well whenever SPI is checked to be off on this Matrix.')));
  };

  // the rules' reason without the heading's own words: "GPIO isn't available: this panel wiring supports one…"
  const why = (reason) => {
    const rest = String(reason || '').replace(/^GPIO isn't available( with this panel's wiring)?:?\s*/, '').replace(/^\((.*)\)$/, '$1');
    return rest ? `${rest.charAt(0).toUpperCase()}${rest.slice(1)}.` : '';
  };

  const scanButton = (label = 'Look for I2C devices') => {
    if (!data.can_scan) return null;   // (looking comes with the hardware helper: design step 7)
    const b = h('button', { type: 'button', class: 'btn', style: 'align-self:flex-start', disabled: scanning || !data.i2c?.on }, scanning ? 'Looking…' : label);
    b.onclick = async () => {
      scanning = true; paint();
      try { data = await post('/api/hardware/scan', {}); } catch (e) { failed = e.message; }
      scanning = false; paint();
      box.querySelector('.hw-scan-result')?.focus();
    };
    return b;
  };

  const SCAN_SAYS = {
    sensor: (f) => [f.sensor || 'A shared sensor', 'Set up below, shared with modules.'],
    given: (f) => [`Given to ${f.module_name}`, null],
    free: () => ['Not in use', null],
    busy: () => [h('span', { class: 'tag' }, 'Busy (UU)'), 'A driver on this Matrix uses it. Not offered.'],
    reserved: () => [h('span', { class: 'tag' }, 'Reserved'), "The HAT's clock. Never offered, never probed."],
  };
  const scanPart = () => {
    const s = data.scan;
    if (!s) return null;
    const skipped = h('p', { class: 'muted tiny flush' }, 'Not looked at, because just reading them can change some chips: 0x30–0x37 and 0x50–0x5F. A module that lists one of these can still be given it in its card.');
    if (!s.found?.length) {
      return h('div', { class: 'stack-s hw-scan-result', tabindex: '-1' }, h('div', { class: 'hw-callout' }, h('strong', null, 'Nothing found'),
        h('span', null, 'Check the wiring with the power off: 3.3 V (never 5 V), ground, SDA to header pin 3 and SCL to pin 5.')), skipped);
    }
    return h('div', { class: 'stack-s hw-scan-result', tabindex: '-1' }, h('p', { class: 'tiny flush' }, 'Found just now:'),
      h('ul', { class: 'ask-list' }, s.found.map((f) => {
        const [what, note] = (SCAN_SAYS[f.state] || SCAN_SAYS.free)(f);
        return h('li', { 'data-found': f.address }, h('span', { class: 'row between gap-s small' }, h('span', { class: 'mono' }, f.address), typeof what === 'string' ? h('span', { class: f.state === 'free' ? 'muted' : null }, what) : what),
          note ? h('span', { class: 'tiny muted' }, note) : null,
          f.state === 'free' && isPower(f.address) ? h('span', { class: 'tiny hw-yellow' }, 'Often a power or charging chip: never suggested to a module.') : null,
          f.state === 'free' && f.drivers?.length ? setUp(f) : null);
      })), skipped);
  };

  // "Set up as a sensor": a chip at one of the known kinds' addresses, shared with every module that reads its kind
  const setUp = (f) => {
    if (setting !== f.address) {
      return h('button', { type: 'button', class: 'btn small-btn', style: 'align-self:flex-start', onclick: () => { setting = f.address; paint(); box.querySelector('.hw-setup input')?.focus(); } }, 'Set up as a sensor');
    }
    const light = (d) => d === 'bh1750';
    const pick = h('select', { class: 'input', id: `hw-driver-${f.address}` }, f.drivers.map((d) => h('option', { value: d.id }, d.label)));
    const name = h('input', { class: 'input', id: `hw-name-${f.address}`, maxlength: 30, value: light(f.drivers[0].id) ? 'Light sensor' : 'Room sensor', autocomplete: 'off' });
    const save = h('button', { type: 'submit', class: 'btn primary small-btn' }, 'Set up');
    const form = h('form', { class: 'stack-s hw-setup', novalidate: true },
      f.drivers.length > 1 ? h('div', { class: 'field-col' }, h('label', { for: pick.id }, 'Which chip is it?'), pick,
        h('span', { class: 'tiny muted' }, `Chips of these kinds can be at ${f.address}: it says on the board.`)) : h('p', { class: 'tiny flush' }, `A ${f.drivers[0].label} at ${f.address}.`),
      h('div', { class: 'field-col' }, h('label', { for: name.id }, 'Its name'), name),
      h('span', { class: 'row gap-s wrap' }, save, h('button', { type: 'button', class: 'btn ghost small-btn', onclick: () => { setting = null; paint(); } }, 'Cancel')));
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      save.disabled = true;
      try { data = await post('/api/hardware/sensors', { address: f.address, driver: pick.value || f.drivers[0].id, name: name.value }); setting = null; toast(`${name.value.trim()} set up`, 'success'); paint(); told(); } catch (e) { save.disabled = false; toast(e.message, 'error', 6000); }
    };
    return form;
  };

  const i2cPart = () => {
    const i = data.i2c || {}, stuck = data.helper?.state === 'stuck';
    if (!i.on) {
      return h('div', { class: 'stack-s' }, heading('I2C'), h('div', { class: 'hw-callout' }, h('strong', null, 'I2C is off on this Matrix'),
        h('span', null, 'Sensors need it. To switch it on, sign in to the Pi, run ', h('span', { class: 'mono' }, 'sudo raspi-config'),
          ', choose Interface Options, then I2C, then restart the Matrix. Buttons work without it.')), scanButton());
    }
    return h('div', { class: 'stack-s' }, heading('I2C'),
      h('p', { class: 'small flush row gap-s hw-line' }, h('span', { class: 'dot ok', 'aria-hidden': 'true' }), h('span', null, `I2C is on · bus ${i.bus} · ${i.khz} kHz`)),
      h('p', { class: 'muted tiny flush' }, `Modules can be given any address except ${i.reserved} (the HAT's clock), 0x00–0x07 and 0x78–0x7F (kept by I2C itself), `
        + 'one a driver on this Matrix uses (UU) and one set up as a shared sensor.'),
      stuck ? h('div', { class: 'hw-callout red', role: 'alert' }, h('strong', null, 'The bus seems stuck: check the wiring'),
        h('span', null, 'Every address gave an error, the last look included. Until it answers again, modules are told “the bus is busy”. The panel isn\'t affected.')) : null,
      scanButton(stuck ? 'Look again' : undefined), scanPart());
  };

  const sensorsPart = () => (data.sensors?.length ? h('div', { class: 'stack-s' }, heading('Sensors (shared)'),
    ...data.sensors.map((s) => h('div', { class: 'hw-item', 'data-sensor': s.id },
      h('span', { class: 'row gap-s small' }, h('span', { class: `dot ${s.ok === false ? 'warn' : s.ok ? 'ok' : ''}`, 'aria-hidden': 'true' }), h('strong', null, s.name), h('span', { class: 'muted' }, `${s.driver} · ${s.address}`)),
      s.reading ? h('span', { class: 'small' }, s.reading) : null,
      s.ok === false && s.problem ? h('span', { class: 'tiny warn' }, `Last read: ${s.problem}`) : null,
      h('span', null, h('span', { class: 'tag' }, 'Unverified driver')),
      s.used_by?.length ? h('span', { class: 'tiny muted' }, `Used by: ${s.used_by.join(', ')}`) : null,
      sensorActions(s)))) : null);

  const sensorActions = (s) => {
    const act = async (how) => { try { data = await how(); editing = null; paint(); told(); } catch (e) { toast(e.message, 'error', 6000); } };
    if (editing === `rename:${s.id}`) {
      const name = h('input', { class: 'input', id: `hw-rename-${s.id}`, maxlength: 30, value: s.name, autocomplete: 'off', 'aria-label': `New name for ${s.name}` });
      const form = h('form', { class: 'row gap-s wrap', novalidate: true }, name, h('button', { type: 'submit', class: 'btn primary small-btn' }, 'Save'),
        h('button', { type: 'button', class: 'btn ghost small-btn', onclick: () => { editing = null; paint(); } }, 'Cancel'));
      form.onsubmit = (ev) => { ev.preventDefault(); act(() => put(`/api/hardware/sensors/${s.id}`, { name: name.value })); };
      return form;
    }
    if (editing === `remove:${s.id}`) {
      return h('div', { class: 'stack-s' }, h('span', { class: 'tiny' }, s.used_by?.length ? `Remove ${s.name}? ${s.used_by.join(', ')} will read another sensor of its kind, or nothing.` : `Remove ${s.name}?`),
        h('span', { class: 'row gap-s wrap' }, h('button', { type: 'button', class: 'btn small-btn danger-btn', onclick: () => act(() => del(`/api/hardware/sensors/${s.id}`)) }, 'Remove'),
          h('button', { type: 'button', class: 'btn ghost small-btn', onclick: () => { editing = null; paint(); } }, 'Keep it')));
    }
    return h('span', { class: 'row gap-s wrap' }, h('button', { type: 'button', class: 'btn small-btn', onclick: () => { editing = `rename:${s.id}`; paint(); box.querySelector(`#hw-rename-${s.id}`)?.focus(); } }, 'Rename'),
      h('button', { type: 'button', class: 'btn small-btn danger-btn', onclick: () => { editing = `remove:${s.id}`; paint(); } }, 'Remove'));
  };

  const givenPart = () => {
    if (!data.given.length) return null;
    const kind = (a) => (a.kind === 'button' ? 'button' : a.kind === 'i2c' ? 'direct access (experimental)' : 'direct access');
    // nothing is checked before the helper (step 7): a plain dot, unless the Matrix says how it is, and amber for a
    // pin this panel's wiring doesn't offer
    const offered = new Set((data.gpio?.pins || []).map((p) => p.gpio));
    const lost = (a) => 'pin' in a && !offered.has(a.pin);
    const dot = (a) => (lost(a) || a.state === 'error' ? 'dot warn' : a.state === 'ok' ? 'dot ok' : 'dot');
    return h('div', { class: 'stack-s' }, heading('Given to modules'), h('ul', { class: 'ask-list' }, data.given.map((a) => h('li', { 'data-given': 'pin' in a ? `gpio${a.pin}` : a.address },
      h('span', { class: 'row gap-s small' }, h('span', { class: dot(a), 'aria-hidden': 'true' }),
        h('span', { class: 'mono' }, 'pin' in a ? `GPIO ${a.pin}` : a.address), h('span', null, 'pin' in a && a.header ? `pin ${a.header} · ${a.label}` : a.label)),
      h('span', { class: 'tiny muted' }, `${a.module_name} · ${kind(a)}${a.state_text ? ` · ${a.state_text}` : ''}`),
      lost(a) ? h('span', { class: 'tiny warn' }, "This panel's wiring doesn't offer this pin, so it won't be used.") : null,
      a.kind === 'button' && a.state === 'ok' && !lost(a) ? testButton(a.module, a.name) : null))));
  };

  const parts = () => {
    const head = h('div', { class: 'hw-top' }, h('h3', { class: 'hw-title', id: 'hw-title' }, 'Hardware'), sw(), h('span', { class: 'tag amber hw-tag' }, EXPERIMENTAL));
    const about = h('p', { class: 'small flush soft' }, 'Lets modules you install use sensors and buttons you wire to this Matrix.', on() ? ' A part you wire up does nothing until a module uses it.' : '');
    if (!on()) return [head, about, offLine()];
    if (!data) return [head, about, h('p', { class: 'muted tiny flush' }, failed ? "Couldn't load what is wired to this Matrix." : 'Loading…')];
    const down = data.helper?.state === 'unavailable' ? h('div', { class: 'stack-s' },
      h('div', { class: 'hw-callout red', role: 'alert' }, h('strong', null, `Hardware unavailable: ${data.helper.reason}`),
        h('span', null, 'The panel keeps playing. It tries again by itself, waiting a little longer each time. Modules are told “hardware unavailable”.')),
      h('p', { class: 'small flush' }, logsLink('See it in Logs'))) : null;
    return [head, about, down, gpioPart(), i2cPart(), sensorsPart(), givenPart(),
      typeof failed === 'string' ? h('p', { class: 'tiny warn flush', role: 'alert' }, failed) : null,
      h('p', { class: 'hw-flicker' }, 'Seeing shimmer, uneven brightness or a stutter on the panel? Switch Hardware off and compare. Then send ',
        logsLink('Logs > Download logs'), " with a note on the project's GitHub issues: nobody has measured this yet.")];
  };
  function paint() { box.replaceChildren(...parts().filter(Boolean)); }   // (replaceChildren would show a null as "null")
  async function load() {
    try { data = await get('/api/hardware'); failed = false; } catch { failed = true; }
    paint();
  }
  // the switch or a shared sensor changed here: the modules' cards and rows look again (js/modsettings.js, settings.js)
  function told() { document.dispatchEvent(new CustomEvent('bongo:hardware-given', { detail: { from: 'box' } })); }
  const heard = (ev) => { if (ev.detail?.from !== 'box') load(); };   // (a module's card gave a pin or an address)
  paint();
  load();
  document.addEventListener('bongo:hardware-given', heard);
  onLeave(() => document.removeEventListener('bongo:hardware-given', heard));
  return box;
}

// -- an imported module's own card -------------------------------------------------------------------------------------
/** A pin or an address given to one of the module's devices (a field of type "gpio" or "i2c", bongo/abilities.py):
 *  { el, value(), wide: true }. ``null`` is "Not connected". A pin another module has is shown, but can't be picked.
 *  ``hw``: the card's "hardware" block (whether Hardware is on, and how each device is: "states"). */
export function hardwareControl(f, id, changed, moduleId = null, hw = null) {
  if (f.type === 'sensor') {   // which shared sensor it reads for one kind (none chosen: the first set up of that kind)
    const sensors = f.sensors || [];
    const sel = h('select', { class: 'input', id, onchange: changed, disabled: !sensors.length },
      sensors.length ? sensors.map((s, k) => h('option', { value: s.id, selected: f.value ? s.id === f.value : k === 0 }, `${s.name} (${s.driver} · ${s.address})`))
        : h('option', { value: '' }, 'No sensor set up'));
    const el = h('div', { class: 'field-col' }, h('label', { for: id }, f.label), sel,
      h('span', { class: 'tiny muted' }, sensors.length ? `Shared: other modules can read it too.${f.now ? ` Now ${f.now}.` : ''}`
        : 'Set one up in Device > Hardware: Look for I2C devices, then Set up as a sensor.'));
    // (left on the first while none was chosen: still none chosen, so it follows the first set up of its kind)
    return { el, value: () => (sel.value === '' || (f.value == null && sel.selectedIndex === 0) ? null : sel.value), wide: true };
  }
  if (f.type === 'gpio') {
    const head = (p) => f.headers?.[p];
    const pins = [...(f.pins || [])];
    if (f.value != null && !pins.includes(f.value)) pins.unshift(f.value);   // (given before the panel changed: shown as it is)
    const sel = h('select', { class: 'input', id, onchange: changed, disabled: !!f.unavailable && f.value == null },
      pins.map((p) => h('option', { value: String(p), selected: p === f.value }, pinText(p, head(p)))),
      h('option', { value: '', selected: f.value == null }, NONE),
      Object.entries(f.taken || {}).map(([p, who]) => h('option', { value: p, disabled: true }, `${pinText(p, head(p), true)} (${who} has it)`)));
    const note = f.device === 'buttons' ? 'Only this module gets its presses.' : 'Only this module sees it open and close.';
    const el = h('div', { class: 'field-col' }, h('label', { for: id }, f.label), sel,
      f.unavailable ? h('span', { class: 'tiny warn' }, `${f.unavailable}. I2C still works.`) : null,
      h('span', { class: 'tiny muted' }, note),
      // (only while Hardware is on and the helper says the button answers: otherwise testing it can't work)
      f.device === 'buttons' && f.value != null && moduleId && hw?.on && hw.states?.[f.name.replace(/^hardware\./, '')] === 'ok'
        ? testButton(moduleId, f.name.replace(/^hardware\./, '')) : null);
    return { el, value: () => (sel.value === '' ? null : Number(sel.value)), wide: true };
  }
  const warnings = f.warnings || {};
  const choices = [...(f.choices || [])];
  const sel = h('select', { class: 'input mono', id },
    choices.map((a) => h('option', { value: a, selected: a === f.value, disabled: a in (f.taken || {}) && a !== f.value },
      a in (f.taken || {}) && a !== f.value ? `${a} (${f.taken[a]} has it)` : a)),
    h('option', { value: '', selected: f.value == null }, NONE));
  const warn = h('div', { class: 'stack-s' });
  const say = () => warn.replaceChildren(...(warnings[sel.value] ? [addressWarning(sel.value, warnings[sel.value], f.label)] : []));
  sel.onchange = () => { say(); changed(); };
  say();
  const el = h('div', { class: 'field-col' },
    h('span', { class: 'row gap-s wrap' }, h('label', { for: id }, `${f.label}: address`), h('span', { class: 'tag amber hw-tag-s' }, 'Direct access · experimental')),
    sel, warn, h('span', { class: 'tiny muted' }, 'It can read this one device and change its settings, nothing else on the bus.'));
  return { el, value: () => (sel.value === '' ? null : sel.value), wide: true };
}

/** What it asks for that Hardware being off stops: "its sensors or button". */
function stopped(asked) {
  const hw = asked || {};
  const out = [];
  if (hw.readings?.length) out.push('its sensors');
  if (hw.buttons?.length) out.push(hw.buttons.length > 1 ? 'its buttons' : 'its button');
  const devices = (hw.gpio_in?.length || 0) + (hw.i2c?.length || 0);
  if (devices) out.push(devices > 1 ? 'its devices' : 'its device');
  return out.length > 1 ? `${out.slice(0, -1).join(', ')} or ${out[out.length - 1]}` : out[0] || 'its hardware';
}

/** The top of a card's hardware part: "Hardware is off on this Matrix" (with the way to switch it on), or that its
 *  direct access is paused for jamming the bus. ``hw``: the card's "hardware" block; ``asked``: its manifest's. */
export function cardHardwareNote(hw, asked) {
  if (!hw) return null;
  if (!hw.on) {
    const link = h('a', { href: href('/settings'), onclick: (ev) => { const box = document.getElementById('hardware'); if (box) { ev.preventDefault(); box.scrollIntoView({ block: 'start' }); box.querySelector('.switch')?.focus(); } } }, 'Switch it on in Device');
    return h('div', { class: 'stack-s' }, h('div', { class: 'hw-callout amber' },
      h('span', null, h('strong', null, 'Hardware is off on this Matrix.'), ` It runs, but can't use ${stopped(asked)}. `, link)),
    h('p', { class: 'muted tiny flush' }, 'Its pins and addresses are kept for when you switch it on.'));
  }
  if (hw.paused) {
    return h('p', { class: 'small flush row gap-s', style: 'align-items:flex-start' }, h('span', { class: 'dot warn', 'aria-hidden': 'true', style: 'margin-top:6px' }),
      h('span', null, 'It kept the I2C bus busy for too long, so its direct access is paused for 30 minutes. Other modules and the sensors carry on.'));
  }
  if (hw.noisy?.length) {   // (an input firing over 200 times a second is ignored for 10 seconds: "too noisy")
    const labels = hw.noisy.map((n) => (hw.asked?.gpio_in || []).find((d) => d.name === n)?.label || n);
    const which = labels.length > 1 ? `${labels.slice(0, -1).join(', ')} and ${labels[labels.length - 1]} are` : `${labels[0]} is`;
    return h('p', { class: 'small flush row gap-s', style: 'align-items:flex-start', 'data-hw': 'noisy' }, h('span', { class: 'dot warn', 'aria-hidden': 'true', style: 'margin-top:6px' }),
      h('span', null, `Too noisy: ${which} changing over 200 times a second, so ${labels.length > 1 ? 'they are' : 'it is'} ignored for 10 seconds. Check the wiring: a loose wire, or an input with no pull-up or pull-down, can do this.`));
  }
  if (hw.sharing?.length) {   // (an I2C device whose requests wait their turn: its tenth of the bus, or all modules' quarter)
    // (the box's own words for each: "waiting its turn: it used its tenth of the bus" or "...: the bus is shared...")
    const said = hw.sharing.map((n) => `${(hw.asked?.i2c || []).find((d) => d.name === n)?.label || n} is ${hw.sharing_text?.[n] || 'waiting its turn'}.`);
    return h('p', { class: 'small flush row gap-s muted', style: 'align-items:flex-start', 'data-hw': 'sharing' }, h('span', { class: 'dot', 'aria-hidden': 'true', style: 'margin-top:6px' }),
      h('span', null, `${said.join(' ')} Some of its requests are told “too many requests” or “the bus is busy” until then. Experimental.`));
  }
  return null;
}

// -- the import review -----------------------------------------------------------------------------------------------
/** One thing it asks for, in the review's list. A hardware entry (``a.key`` "hardware.…") gets the approved layout:
 *  the title in bold, "damage it permanently" stressed, a risky address's warning box, and where its pin is chosen. */
export function askItem(a, asked) {
  if (!a.key.startsWith('hardware.')) return null;
  let detail = a.detail || '';
  for (const w of a.warnings || []) detail = detail.replace(` At ${w.address}: ${w.text}`, '');   // (said in its own box below)
  const [before, after] = detail.split('damage it permanently');
  const text = after === undefined ? detail : [before, h('strong', { class: 'hw-stress' }, 'damage it permanently'), after];
  const kind = a.key.split('.')[1];
  const item = kind === 'i2c' ? (asked?.i2c || []).find((d) => `hardware.i2c.${d.name}` === a.key) : null;
  const one = item?.addresses?.length === 1 ? item.addresses[0] : null;
  const joined = /^From /.test(detail) ? [' ', detail.charAt(0).toLowerCase() + detail.slice(1)] : ['. ', text];   // ("…humidity from sensors on this Matrix")
  return h('li', null, h('span', { class: 'small' }, h('strong', null, a.title), ...joined),
    kind === 'i2c' && !a.warnings?.length ? h('span', { class: 'tiny muted' }, one ? `It expects ${one}. ` : `It can be at ${item?.addresses?.join(' or ')}. `, h('span', { class: 'tag amber hw-tag-s' }, 'Experimental')) : null,
    ...(a.warnings || []).map((w) => h('p', { class: 'hw-callout red small' }, h('span', null, isEeprom(w.address)
      ? [h('strong', null, `It ${one ? 'expects' : 'may use'} ${w.address}, where memory chips (EEPROMs) usually are.`), ` ${w.text}`]
      : [h('strong', null, `It ${one ? 'expects' : 'may use'} ${w.address}, which is often a power or charging chip.`), ' Changing its settings can affect what it powers.']))),
    kind === 'gpio_in' ? h('span', { class: 'tiny muted' }, "You choose its pin in the module's card after installing.") : null);
}

/** The second tick, under "I trust": shown whenever it asks for direct access (``review.raw`` not empty), and needed
 *  before Install. Its words are the Matrix's (``review.raw_tick``), with the devices named. { el, sync(), ticked() }. */
export function secondTick(review, asked, trust, changed) {
  if (!review?.raw?.length) return null;
  const hw = asked || {};
  const devices = [...(hw.i2c || []).map((d) => `the ${inSentence(d.label)} ${d.addresses.length === 1 ? `at ${d.addresses[0]}` : 'at the address you choose'}`),
    ...(hw.gpio_in || []).map((d) => `the ${inSentence(d.label)} on a pin you choose`)];
  const listed = devices.length < 3 ? devices.join(', and ') : `${devices.slice(0, -1).join(', ')}, and ${devices[devices.length - 1]}`;
  const one = devices.length === 1;
  const [lead, ...rest] = review.raw_tick.split(' (experimental, untested on real hardware)');
  let tail = rest.join('').replace(/^[.:]\s*/, '');
  let first = lead;
  if (one) { first = first.replace('these devices', 'this device').replace('these inputs', 'this input'); tail = tail.replace('to them', 'to it'); }
  const eeprom = (hw.i2c || []).some((d) => d.addresses.some(isEeprom));
  if (tail && (hw.i2c || []).length) tail = tail.replace(/\.$/, eeprom ? ', and some can be permanent, such as overwriting what the chip stores.' : ', and some can be permanent.');
  const raw = h('input', { type: 'checkbox', class: 'check', id: 'import-raw', disabled: !trust.checked, onchange: changed });
  const box = h('label', { class: 'hw-tick', for: 'import-raw' }, raw, h('span', { class: 'small' }, h('strong', null, first),
    ` (experimental, untested on real hardware): ${listed}.${tail ? ` ${tail}` : ''}`));
  const sync = () => { raw.disabled = !trust.checked; if (!trust.checked) raw.checked = false; box.classList.toggle('off', !trust.checked); };
  sync();
  return { el: box, sync, ticked: () => raw.checked };
}

/** "Hardware is off on this Matrix": it installs anyway (the review's note, beside "It's code that runs…"). */
export function reviewOffNote(review, asked) {
  if (!review || review.on) return null;
  const hw = asked || {};
  const devices = (hw.i2c?.length || 0) + (hw.gpio_in?.length || 0) + (hw.buttons?.length || 0);
  const what = devices === 1 && !hw.readings?.length ? 'the device' : 'its hardware';
  const where = hw.i2c?.length && !hw.gpio_in?.length && !hw.buttons?.length ? (hw.i2c.length === 1 ? 'the address' : 'the addresses')
    : hw.i2c?.length ? 'its pins and addresses' : devices ? (devices === 1 ? 'the pin' : 'the pins') : null;
  return h('div', { class: 'note' }, icon('info'), h('div', null, `Hardware is off on this Matrix. It installs anyway, and can use ${what} once you switch Hardware on in Device`
    + (where ? ` and give it ${where} in its card.` : '.')));
}
