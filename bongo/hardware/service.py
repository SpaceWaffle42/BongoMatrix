"""Hardware in the running display: started once the panel is up and only while Settings > Device > Hardware is on
(``follow``), stopped when it is switched off. What the Hardware box shows (``status``) and its "Look for I2C devices"
(``scan``) come from here, in the shape the box draws (hardware-scoping.md, section 7).

The fake bus is in use when ``BONGO_HARDWARE_FAKE`` names a file describing it (``fake.py``): for CI, previews and
authors' own tests. Off, this module is never imported.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from bongo.hardware import rules

log = logging.getLogger("bongo.hardware")

_lock = threading.Lock()
_running = None          # (Supervisor, Broker) while on
_last_scan = [None]      # what "Look for I2C devices" last found (forgotten when hardware stops)
_live = [None]           # the display's Live, for a press while the module is on the panel (``follow``)
_tests: dict = {}        # (module, button) -> {"until": monotonic s, "pressed": bool}: the owner's "Test the button"
TEST_FOR = 20.0          # s a "Test the button" waits for a press
SHARING = {"share": "waiting its turn: it used its tenth of the bus",
           "budget": "waiting its turn: the bus is shared with the sensors and other modules"}


FAKE_UNREADABLE = "the fake bus file couldn't be read"


def fake_spec() -> dict | None:
    """The fake bus and chip ``BONGO_HARDWARE_FAKE`` names, or None when it names nothing. A file that names one but
    can't be read or used raises ``ValueError(FAKE_UNREADABLE)``: the helper isn't started (never the real bus instead)."""
    from bongo.hardware import fake
    path = os.environ.get("BONGO_HARDWARE_FAKE")
    if not path:
        return None
    spec = fake.load(path)
    if spec is None or not fake.usable(spec):
        raise ValueError(FAKE_UNREADABLE)
    return spec


def follow(config: dict, load, live=None) -> None:
    """Make hardware match the switch in ``config`` (``load()``: the saved config, read again when it is needed).
    Called by the display after the panel is up, and again after every save. ``live``: where presses go while the
    module is on the panel."""
    from bongo import config as cfg
    if live is not None:
        _live[0] = live
    if cfg.hardware_enabled(config):
        start(load)
        wake()
    else:
        stop()


def start(load, fake: dict | None = None, enforced: bool | None = None):
    global _running
    from bongo.hardware.broker import Broker, Supervisor
    from bongo.sandbox import jail
    with _lock:
        if _running is not None:
            return _running
        problem = None
        if fake is None:
            try:
                fake = fake_spec()
            except ValueError as error:
                problem = str(error)
                log.warning("hardware: %s (BONGO_HARDWARE_FAKE): the helper isn't started", problem)
            else:
                if fake is not None:
                    log.info("hardware: the fake bus and GPIO chip are in use (BONGO_HARDWARE_FAKE), not real hardware")
        supervisor = Supervisor(load, fake=fake, enforced=enforced, problem=problem)
        broker = Broker(supervisor, jail.run_dir() / "hardware.sock")
        broker.on_press = pressed
        try:
            broker.start()
        except OSError as error:
            log.warning("hardware: the broker's socket couldn't be made: %s", error)
        supervisor.start()
        _running = (supervisor, broker)
        log.info("hardware: on (experimental, untested on real hardware)")
        # (no atexit hook here: the display registers one, run after the background tasks' stop: __main__)
    renew_children()
    return _running


def stop(renew: bool = True) -> None:
    """Switched off (``renew``: the modules with direct access start afresh, to be told "hardware is off"), or the
    Matrix is stopping (``renew`` False)."""
    global _running
    with _lock:
        running, _running = _running, None
    _last_scan[0] = None
    _tests.clear()
    if running is not None:
        supervisor, broker = running
        broker.stop()
        supervisor.stop()
        log.info("hardware: off")
        if renew:
            renew_children()


def renew_children() -> None:
    """Switching Hardware on makes a new broker socket, and switching it off takes it away; a module's process has the
    one that was there when it started (bound into its jail). So the running processes of the modules whose owner
    agreed to direct access are ended and start again at their next screen or tick, with the socket as it is now
    (``remote.renew``). Done in the background: a save never waits on a module's ``stop``."""
    import sys
    remote = sys.modules.get("bongo.sandbox.remote")
    if remote is None or not remote.CHILDREN:
        return
    from bongo import abilities, addons
    try:
        installed = addons.installed()
    except Exception:  # noqa: BLE001 - nothing to renew if the list can't be read
        return
    for module_id in list(remote.CHILDREN):
        info = installed.get(module_id)
        if isinstance(info, dict) and abilities.raw_granted(info):
            threading.Thread(target=remote.renew, args=(module_id,), daemon=True, name=f"hardware-renew-{module_id}").start()


def wake() -> None:
    """Something may have changed (a save): check what is given now, not at the next look."""
    running = _running
    if running is not None:
        running[0].changed.set()


def socket_for(spec: dict) -> str | None:
    """The broker's socket, for an installed module's child whose owner agreed to its raw access (``raw_granted``):
    bound into its jail; else None. Keyed on the child's own id only (``spec["id"]``), never ``module_id``, so the
    import's try-out of an installed module never gets it. Decided from the record, not from the broker's live grants,
    so a child started before the helper's first configure still gets it. A child started while Hardware was off has
    none: switching it on makes a new socket, so those children are started afresh then (``renew_children``)."""
    running = _running
    if running is None or running[1].server is None:
        return None
    from bongo import abilities, addons
    info = addons.installed().get(spec.get("id"))
    return str(running[1].path) if isinstance(info, dict) and abilities.raw_granted(info) else None


def status() -> dict:
    """What the Hardware box draws of the helper, in the shape step 5's /api/hardware sends and hardware.js reads:
    {"helper": {"state", "reason"} or None, "can_scan": bool, "scan": the last look's result or None, "refused": [...]}.
    States: "running", "starting", "unavailable" (with the reason), "stuck" (the bus seems stuck: check the wiring).
    The known kinds (step 8) add "sensors" ({id: {"ok", "values", "reason"?, "age"?}} for the shared sensors the helper
    reads), "routes" ({module: {kind: sensor id}}) and "given" ({"module/name": {"state": "ok" | "error", "state_text"?}}
    for what is given to modules: "answering", or why it isn't given). Direct access (step 9a) adds "trouble": "noisy"
    (an input ignored for 10 s for firing over 200 times a second) or "paused" (the module's 30-minute bar). An I2C
    device (step 9b) says "answering" or "not answering" after its module's last request, and "trouble": "sharing"
    ("waiting its turn") while its requests are turned away for its share of the bus or for all modules' budget."""
    running = _running
    if running is None:
        return {"helper": None, "can_scan": False, "scan": None, "refused": [], "sensors": {}, "routes": {}, "given": {}}
    supervisor, broker = running
    state = supervisor.state
    helper = {"state": state, "reason": supervisor.reason}
    if state == "running" and supervisor.bus == "stuck":
        helper = {"state": "stuck", "reason": "the bus seems stuck: check the wiring"}
    now = time.monotonic()
    sensors = {}
    for s in supervisor.sensors:
        r = supervisor.readings.get(s["id"])
        sensors[s["id"]] = {"ok": None, "values": {}} if r is None else {
            "ok": r["ok"], "values": dict(r.get("values", {})), **({"reason": r["reason"]} if r.get("reason") else {}),
            **({"age": round(now - r["good_at"], 1)} if r.get("good_at") is not None else {})}
    for r in supervisor.sensors_refused:
        sensors[r["id"]] = {"ok": False, "values": {}, "refused": r["reason"]}
    given = {}
    if state == "running":
        with broker.lock:
            for owner, names in broker.grants.items():
                for name, g in names.items():
                    one = {"state": "ok"}
                    if g["kind"] == "i2c" and (owner, name) in broker.answered:
                        one = ({"state": "ok", "state_text": "answering"} if broker.answered[(owner, name)]
                               else {"state": "error", "state_text": "not answering"})
                    waited = broker.waiting_turn(owner, name, now) if g["kind"] == "i2c" else None
                    if waited:                         # (not wrong: its requests wait while the bus is shared)
                        one = {"state": "ok", "trouble": "sharing", "state_text": SHARING[waited]}
                    account = broker.accounts.get(owner)
                    if g["kind"] != "button" and account is not None and account.paused_until > now:
                        one = {"state": "error", "state_text": "paused for 30 minutes: it kept the I2C bus busy",
                               "trouble": "paused"}
                    elif g["kind"] == "gpio_in" and account is not None and account.muted.get(name, 0) > now:
                        one = {"state": "error", "state_text": "too noisy: ignored for 10 seconds", "trouble": "noisy"}
                    given[f"{owner}/{name}"] = one
        for r in supervisor.refused:
            given[f"{r['owner']}/{r['name']}"] = {"state": "error", "state_text": f"not given: {r['reason']}"}
    return {"helper": helper, "can_scan": state == "running" and bool(supervisor.ready.get("i2c")),
            "scan": _last_scan[0], "refused": list(supervisor.refused), "sensors": sensors,
            "routes": {k: dict(v) for k, v in supervisor.routes.items()}, "given": given}


def readings_for(module_id: str, kinds) -> dict:
    """What a module may read now, for each kind it asked for (``kinds``), from the sensor its card chose or the first
    that gives it: {kind: {"value", "unit", "at" (a timestamp), "ok"}}. A read that failed is {"value": None, "ok": False}.
    Sent with each of its frames and ticks (as the panel's status is); cheap: no file is read and nothing is asked."""
    running = _running
    if running is None or not kinds:
        return {}
    supervisor = running[0]
    route = supervisor.routes.get(module_id) or {}
    now, wall = time.monotonic(), time.time()
    out = {}
    for kind in kinds:
        r = supervisor.readings.get(route.get(kind)) if route.get(kind) else None
        if not r or kind not in rules.UNITS:
            continue
        if r["ok"] and kind in r["values"] and supervisor.state == "running":   # (the helper down: nothing is read)
            out[kind] = {"value": r["values"][kind], "unit": rules.UNITS[kind], "at": wall - (now - r["good_at"]), "ok": True}
        else:
            out[kind] = {"value": None, "unit": rules.UNITS[kind], "at": wall - (now - r["tried_at"]), "ok": False}
    return out


# -- buttons: a press goes to the owner's "Test the button" if one is waiting, otherwise to the module ----------------
def test_button(module_id: str, name: str) -> str | None:
    """Start the owner's "Test the button" for one of a module's buttons: the next press within ``TEST_FOR`` seconds
    is caught here (not passed to the module). None, or why it can't be tested now."""
    running = _running
    if running is None:
        return "hardware is off"
    supervisor, broker = running
    if supervisor.state != "running":
        return "the hardware helper isn't running"
    with broker.lock:
        grant = (broker.grants.get(module_id) or {}).get(name)
    if grant is None or grant["kind"] != "button":
        return "that button isn't given a pin that works now"
    _tests[(module_id, name)] = {"until": time.monotonic() + TEST_FOR, "pressed": False}
    return None


def test_state(module_id: str, name: str) -> str | None:
    """"waiting", "pressed" or "over" (no press in time); None if it isn't being tested."""
    test = _tests.get((module_id, name))
    if test is None:
        return None
    if test["pressed"]:
        return "pressed"
    return "waiting" if time.monotonic() < test["until"] else "over"


def pressed(module_id: str, name: str) -> None:
    """A button's press, from the helper (debounced; short presses only)."""
    test = _tests.get((module_id, name))
    if test is not None and not test["pressed"] and time.monotonic() < test["until"]:
        test["pressed"] = True
        return
    deliver(module_id, name)


def deliver(module_id: str, name: str) -> None:
    """Pass a press on to the module: to its screen's ``Style.press`` while one of its screens is on the panel, else to
    its background task at the next tick (``Background.press``), else it is dropped. Previews never get one."""
    import sys
    live = _live[0]
    entry = getattr(live, "entry", None)
    if live is not None and entry is not None and getattr(entry, "module", None) == module_id:
        live.press(module_id, name)
        return
    background = sys.modules.get("bongo.sandbox.background")
    runner = background.RUNNERS.get(module_id) if background is not None else None
    if runner is not None:
        runner.press(name)
        return
    log.debug("hardware: a press of %s's %s, dropped (it isn't on the panel and has no background task)", module_id, name)


def paused(module_id: str) -> bool:
    """Whether a module's direct access is paused for jamming the bus (its card says so: ``hw.paused``)."""
    running = _running
    return bool(running and running[1].paused(module_id))


def scan() -> dict:
    """"Look for I2C devices": {"found": [{"address": "0x44", "state": "free" | "busy" | "given" | "sensor",
    "module_name"?, "sensor"? (its name), "drivers"? (a free one's possible known kinds)}]},
    or {"error": reason}. Only when asked and only while on; 0x30-0x37, 0x50-0x5F and 0x68 are never probed."""
    running = _running
    if running is None:
        return {"error": "hardware is off"}
    supervisor, _ = running
    from bongo.hardware import wire
    reply = supervisor.ask({"op": "scan"}, 12.0)
    if not reply.get("ok"):
        return {"error": wire.REASONS.get(reply.get("reason"), "hardware unavailable")}
    from bongo import abilities
    given = {}
    try:
        for a in abilities.STORE.assignments():
            if a.get("kind") == "i2c":
                given[rules.parse_address(a["address"])] = a.get("module_name") or a["module"]
    except (OSError, ValueError, KeyError):
        pass
    shared = {rules.parse_address(x["address"]): x["name"] for x in abilities.SENSORS.all()}
    found = []
    for f in reply.get("found", []):
        if f["state"] == "error":
            continue
        one = {"address": f"0x{f['address']:02x}"}
        if f["state"] == "uu":
            one["state"] = "busy"
        elif f["address"] in shared:
            one.update(state="sensor", sensor=shared[f["address"]])
        elif f["address"] in given:
            one.update(state="given", module_name=given[f["address"]])
        else:
            one["state"] = "free"
            if drivers := rules.drivers_at(f["address"]):     # (it may be one of the known kinds: "Set up as a sensor")
                one["drivers"] = [{"id": d, "label": rules.DRIVERS[d]["label"]} for d in drivers]
        found.append(one)
    _last_scan[0] = {"found": found}
    return {"found": found, "stuck": supervisor.bus == "stuck"}
