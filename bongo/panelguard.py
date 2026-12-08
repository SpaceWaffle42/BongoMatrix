"""A way back from a panel setting that leaves the panel blank (Settings > Device > Advanced: panel).

Rows, columns, chained panels, parallel chains and the hardware mapping are read once when the display starts, and a wrong
one can start fine and show nothing. So the Matrix keeps the panel settings that last worked (``panel-good.json``, written
once the display has run steadily for STABLE_SECONDS) and treats a start with different ones as a trial:

* the dashboard asks "Keep these panel settings?" for KEEP_SECONDS; no answer, or "Go back now", and the old ones are
  put back and the display restarts;
* a display that doesn't come up (it stops before the trial is kept) gets MAX_STARTS starts, then they are put back too.

Settings that can't blank the panel (timing, PWM, colour order) don't start a trial. A reverted trial leaves a note
(``panel-reverted.json``) that the dashboard shows until it is dismissed.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from bongo import config as cfg
from bongo import durable

log = logging.getLogger("bongo.panelguard")

RISK = ("rows", "cols", "chain_length", "parallel", "hardware_mapping")   # can leave the panel blank
KEYS = RISK + ("gpio_slowdown", "limit_refresh", "rgb_sequence") + cfg.PANEL_OPTIONAL   # all read once when the display starts
FALLBACK = {"rows": 32, "cols": 64, "chain_length": 1, "parallel": 1, "hardware_mapping": "adafruit-hat-pwm",
            "gpio_slowdown": 4, "limit_refresh": 0, "rgb_sequence": "RGB",   # what the driver runs with when a key is unset;
            "pwm_bits": None, "pwm_lsb_nanoseconds": None, "pwm_dither_bits": None}   # None: not set (the library's own)
GOOD, TRIAL, NOTICE = "panel-good.json", "panel-trial.json", "panel-reverted.json"
KEEP_SECONDS = 60      # how long the dashboard asks before going back
STABLE_SECONDS = 30    # steady running before settings count as having worked
MAX_STARTS = 2         # starts a trial gets without being kept


def snapshot(panel: dict | None) -> dict:
    panel = panel or {}
    return {key: panel.get(key, FALLBACK[key]) for key in KEYS}


def risk(panel: dict | None) -> dict:
    return {key: value for key, value in snapshot(panel).items() if key in RISK}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    durable.write_text(path, json.dumps(data))   # whole or not at all, on the card for good (a power cut here is the very case)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _restart_display() -> bool:
    """Ask for the display to restart. False when it can't be done from here (no systemctl: a container, say)."""
    from bongo import power
    if power.available() and not power.pending():
        power.restart("display", "the panel settings check")
        return True
    if power.pending():
        return True   # a restart is already on its way
    log.warning("the panel settings were put back, but the display can't be restarted from here: restart it to use them")
    return False


class Guard:
    def __init__(self, config_path, clock=time.monotonic, restart=_restart_display):
        self.config_path = Path(config_path)
        self.data = self.config_path.parent
        self.clock, self.restart = clock, restart
        self.trial: dict | None = None      # {"was": snapshot, "trying": risk, "until": clock time or None}
        self.reverted: dict | None = cfg._read(self.data / NOTICE)
        self._up: float | None = None       # when the display came up
        self.restart_needed = False         # the settings were put back but the display can't restart itself: it still runs the tried ones
        self._seen = -STABLE_SECONDS        # when the running settings were last noted as working
        self.running: dict = snapshot(cfg.load(self.config_path)["panel"])   # what the display was started with
        self._lock = threading.RLock()
        self.save_lock = threading.RLock()   # replaced by the web app's own save lock (see ``register``)

    # -- at start --------------------------------------------------------------------------------------------
    def at_start(self) -> dict:
        """Before the panel is driven: begin a trial if the panel settings differ from the ones that last worked, or put the
        old ones back when a trial's starts are used up. Returns the config the display should run with."""
        with self._lock:
            config = cfg.load(self.config_path)
            self.running = snapshot(config["panel"])
            good = cfg._read(self.data / GOOD)
            good = snapshot(good) if good else None   # (a file with keys missing counts them as the defaults)
            trying = risk(config["panel"])
            if not good or all(good.get(key) == value for key, value in trying.items()):
                _remove(self.data / TRIAL)
                self.trial = None
                return config
            seen = cfg._read(self.data / TRIAL)
            starts = (seen or {}).get("starts", 0) if (seen or {}).get("trying") == trying else 0
            starts += 1
            if starts > MAX_STARTS:
                self._put_back(good, trying, "the display did not stay up with them")   # (and it runs the old ones from here)
                return cfg.load(self.config_path)
            _write(self.data / TRIAL, {"trying": trying, "starts": starts})
            self.trial = {"was": snapshot(good), "trying": trying, "until": None}
            return config

    def display_up(self) -> None:
        """The panel is being driven and the dashboard is up: the question starts now."""
        with self._lock:
            self._up = self.clock()
            if self.trial:
                self.trial["until"] = self._up + KEEP_SECONDS

    def safe_start(self, panel: dict) -> None:
        """A safe start (bongo/crashloop.py) drives ``panel`` instead of the saved settings: a trial that was running is set
        aside (its file goes, so its starts don't count; the saved config is left alone) and is tried again, from its first
        start, once the safe start ends. What is driven now is what may be noted as having worked."""
        with self._lock:
            if self.trial or (self.data / TRIAL).exists():
                from bongo.notices import LOG
                log.warning("%s", LOG["trial_ended"])
            _remove(self.data / TRIAL)
            self.trial = None
            self.running = snapshot(panel)

    # -- what happens next -------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Once a second (see ``watch``): go back when a trial runs out, and note settings that have worked."""
        with self._lock:
            now = self.clock()
            if self.trial and self.trial["until"] is not None and now >= self.trial["until"]:
                self._back("they were not kept within %d seconds" % KEEP_SECONDS)
            elif not self.trial and self._up is not None and now - self._up >= STABLE_SECONDS and now - self._seen >= STABLE_SECONDS:
                self._seen = now
                self._remember()

    def watch(self, stop: threading.Event) -> None:
        while not stop.wait(1.0):
            try:
                self.tick()
            except Exception as error:   # noqa: BLE001 - a safety net never stops the display
                log.warning("panel settings check: %s", error)

    def _remember(self) -> None:   # (what is running, not what is saved: a saved change that hasn't started yet hasn't worked)
        if cfg._read(self.data / GOOD) != self.running:
            _write(self.data / GOOD, self.running)

    def keep(self) -> bool:
        with self._lock:
            if not self.trial:
                return False
            _write(self.data / GOOD, self.running)
            _remove(self.data / TRIAL)
            _remove(self.data / NOTICE)
            self.trial, self.reverted = None, None
            return True

    def go_back(self) -> bool:
        with self._lock:
            if not self.trial:
                return False
            self._back("you chose to go back")
            return True

    def _back(self, why: str) -> None:
        good = snapshot(cfg._read(self.data / GOOD) or self.trial["was"])
        driving = self.running   # what the display is driving now: the tried settings
        self._put_back(good, self.trial["trying"], why)
        self._up = None   # until the restart, nothing more is noted as having worked
        if self.restart() is False:   # (None, from a stand-in, counts as done) it can't restart: it keeps driving the tried ones
            self.running, self.restart_needed = driving, True

    def _write_panel(self, good: dict) -> dict:
        """Put the given panel settings into the config. One save at a time with the web's own saves (so neither is lost), and
        margins that would not fit the earlier size are cleared: a panel with no visible area plays nothing."""
        with self.save_lock:
            config = cfg.load(self.config_path)
            config["panel"] = cfg.merge_panel(config["panel"], {key: good[key] for key in KEYS if key in good})   # (None: unset)
            try:
                cfg.safe_area(config)
            except ValueError:
                config["safe_area"] = {**config.get("safe_area", {}), "top": 0, "right": 0, "bottom": 0, "left": 0}
            cfg.save(config, self.config_path)
        return config

    def _put_back(self, good: dict, tried: dict, why: str) -> None:
        config = self._write_panel(good)
        self.running = snapshot(config["panel"])   # the settings that were rejected are not what a display started now would run
        self.reverted = {"tried": tried, "back_to": {key: good.get(key) for key in RISK}, "why": why, "at": time.time()}
        _write(self.data / NOTICE, self.reverted)
        _remove(self.data / TRIAL)
        self.trial = None
        log.warning("panel settings put back (%s): %s", why, tried)

    # -- from the dashboard ----------------------------------------------------------------------------------
    def can_restore(self) -> bool:
        good = cfg._read(self.data / GOOD)
        return bool(good) and snapshot(good) != snapshot(cfg.load(self.config_path)["panel"])

    def restore(self) -> bool:
        """Put the last working panel settings into the config (the display needs a restart to use them)."""
        with self._lock:
            good = cfg._read(self.data / GOOD)
            if not good:
                return False
            self._write_panel(snapshot(good))   # (a key missing from the file counts as its fallback: a PWM setting is cleared)
            _remove(self.data / NOTICE)
            self.reverted = None
            return True

    def dismiss(self) -> None:
        with self._lock:
            _remove(self.data / NOTICE)
            self.reverted = None

    def status(self, running: dict | None = None) -> dict:
        with self._lock:
            running = self.running if running is None else running
            left = None
            if self.trial and self.trial["until"] is not None:
                left = max(0, int(round(self.trial["until"] - self.clock())))
            return {"running": snapshot(running), "restart_needed": self.restart_needed,
                    "trial": None if not self.trial else {"left": left, "was": self.trial["was"], "trying": self.trial["trying"]},
                    "reverted": self.reverted, "can_restore": self.can_restore()}


_guard: Guard | None = None


def install(guard: Guard | None) -> None:
    global _guard
    _guard = guard


def current() -> Guard | None:
    return _guard


def register(app, body, save_lock=None) -> None:
    """The dashboard's routes (behind the same pairing and JSON-only rules as every /api/ path)."""
    from flask import jsonify
    if save_lock is not None and _guard is not None:
        _guard.save_lock = save_lock

    @app.get("/api/panel/guard")
    def panel_guard_status():
        g = current()
        if g is None:
            return jsonify(running=snapshot(None), trial=None, reverted=None, can_restore=False, active=False)
        return jsonify(active=True, **g.status())

    @app.post("/api/panel/keep")
    def panel_keep():
        g = current()
        return jsonify(ok=bool(g and g.keep()))

    @app.post("/api/panel/back")
    def panel_back():
        g = current()
        return jsonify(ok=bool(g and g.go_back()))

    @app.post("/api/panel/restore")
    def panel_restore():
        g = current()
        if not (g and g.restore()):
            return jsonify(error="There are no earlier working panel settings to go back to yet"), 409
        from bongo import power
        if power.pending():
            return jsonify(ok=True)   # a restart is already on its way
        if power.available():
            power.restart("display", "restoring the last working panel settings")
            return jsonify(ok=True)
        return jsonify(ok=True, restart_needed=True)   # nothing here can restart the display: it must be done by hand

    @app.post("/api/panel/dismiss")
    def panel_dismiss():
        g = current()
        if g:
            g.dismiss()
        return jsonify(ok=True)
