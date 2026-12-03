"""Hardware in the running display: started once the panel is up and only while Settings > Device > Hardware is on
(``follow``), stopped when it is switched off. What the Hardware box shows (``status``) and its "Look for I2C devices"
(``scan``) come from here, in the shape the box draws (hardware-scoping.md, section 7).

The fake bus is in use when ``BONGO_HARDWARE_FAKE`` names a file describing it (``fake.py``): for CI, previews and
authors' own tests. Off, this module is never imported.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading

from bongo.hardware import rules

log = logging.getLogger("bongo.hardware")

_lock = threading.Lock()
_running = None          # (Supervisor, Broker) while on
_last_scan = [None]      # what "Look for I2C devices" last found (forgotten when hardware stops)


def fake_spec() -> dict | None:
    from bongo.hardware import fake
    return fake.load(os.environ.get("BONGO_HARDWARE_FAKE"))


def follow(config: dict, load) -> None:
    """Make hardware match the switch in ``config`` (``load()``: the saved config, read again when it is needed).
    Called by the display after the panel is up, and again after every save."""
    from bongo import config as cfg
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
        supervisor = Supervisor(load, fake=fake if fake is not None else fake_spec(), enforced=enforced)
        broker = Broker(supervisor, jail.run_dir() / "hardware.sock")
        try:
            broker.start()
        except OSError as error:
            log.warning("hardware: the broker's socket couldn't be made: %s", error)
        supervisor.start()
        _running = (supervisor, broker)
        log.info("hardware: on (experimental, untested on real hardware)")
    atexit.register(stop)
    return _running


def stop() -> None:
    global _running
    with _lock:
        running, _running = _running, None
    _last_scan[0] = None
    if running is not None:
        supervisor, broker = running
        broker.stop()
        supervisor.stop()
        log.info("hardware: off")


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
    none: switching it on makes a new socket, and running children get it when they next start (step 9a)."""
    running = _running
    if running is None or running[1].server is None:
        return None
    from bongo import abilities, addons
    info = addons.installed().get(spec.get("id"))
    return str(running[1].path) if isinstance(info, dict) and abilities.raw_granted(info) else None


def status() -> dict:
    """What the Hardware box draws of the helper, in the shape step 5's /api/hardware sends and hardware.js reads:
    {"helper": {"state", "reason"} or None, "can_scan": bool, "scan": the last look's result or None, "refused": [...]}.
    States: "running", "starting", "unavailable" (with the reason), "stuck" (the bus seems stuck: check the wiring)."""
    running = _running
    if running is None:
        return {"helper": None, "can_scan": False, "scan": None, "refused": []}
    supervisor, broker = running
    state = supervisor.state
    helper = {"state": state, "reason": supervisor.reason}
    if state == "running" and supervisor.bus == "stuck":
        helper = {"state": "stuck", "reason": "the bus seems stuck: check the wiring"}
    return {"helper": helper, "can_scan": state == "running" and bool(supervisor.ready.get("i2c")),
            "scan": _last_scan[0], "refused": list(supervisor.refused)}


def paused(module_id: str) -> bool:
    """Whether a module's direct access is paused for jamming the bus (its card says so: ``hw.paused``)."""
    running = _running
    return bool(running and running[1].paused(module_id))


def scan() -> dict:
    """"Look for I2C devices": {"found": [{"address": "0x44", "state": "free" | "busy" | "given", "module_name"?}]},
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
    found = []
    for f in reply.get("found", []):
        if f["state"] == "error":
            continue
        one = {"address": f"0x{f['address']:02x}"}
        if f["state"] == "uu":
            one["state"] = "busy"
        elif f["address"] in given:
            one.update(state="given", module_name=given[f["address"]])
        else:
            one["state"] = "free"
        found.append(one)
    _last_scan[0] = {"found": found}
    return {"found": found, "stuck": supervisor.bus == "stuck"}
