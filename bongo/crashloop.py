"""Safe start: a display that keeps failing to start starts with the default settings (failure-modes council 30 Nov,
E: the crash-loop stopgap; details decided by the council on 8 Dec, overnight/council/W1-decision.md).

systemd starts the display again whenever it stops (``Restart=on-failure``), so a display whose settings stop it
starting restarts for ever with a dark panel. So every start is written down in ``data/start-tries.json`` (``begin``),
and the list is emptied once the display has stayed up for ``HEALTHY_SECONDS`` after its panel came on *and* its
player is showing frames (``Healthy``). A run stopped on purpose takes its own try back (``take_back``): SIGTERM once
the panel is up (``ready``: systemctl stop or restart, an update, Restart in the dashboard), Ctrl+C, or a second
``bongo run`` that finds the panel already driven. A SIGTERM *before* the panel is up stays counted: that is how
systemd ends a start that hangs past its start timeout. ``TRIES`` starts within ``WINDOW_SECONDS`` that never got
going are a loop: the next start is a **safe start**:

- it plays the defaults with a few of the device's own settings kept (``safe_config``): the panel settings that last
  worked, the safe area, the dashboard's address, the time zone and the Wi-Fi/offline settings; it shows the big clock;
- the real config on disk is never touched (nothing in a safe start saves it);
- it lasts, across restarts of the display, until the config changes (a dashboard save, a restored backup), the
  owner presses "Use my settings again" (``leave``), a new version is installed, or the Pi restarts (the real settings
  get one more round). A safe start that itself fails stays a safe start. The updater counts a safe start as not
  good (bongo/update.py), and deletes the file before it restarts the display.

Tries count only in the same boot of the Pi (``boot_id``) on the system's monotonic clock, which never jumps when the
clock is first set from the network: a power cut is not a crash loop. A card that can't be written (full, read-only)
never makes a loop: nothing can add up, and the log says so. A damaged file counts as empty.

This is a stopgap until the supervisor of claude/power-loss-design.md, which may read, empty or take over this one
file; it adds nothing under deploy/. What it can't see (for the supervisor):

- a display that runs, shows frames for more than ``HEALTHY_SECONDS`` and then stops, over and over (each start
  counts as healthy);
- a cycle longer than ``WINDOW_SECONDS / TRIES`` (240 s) per try: 5 of them never fit in the window;
- a display that can't even load its code (bongo/__main__.py ``rescue``, before this runs).
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path

from bongo import durable
from bongo.notices import LOG

log = logging.getLogger("bongo.crashloop")

FILE = "start-tries.json"
TRIES = 5                 # starts within the window that never got going (council 30 Nov)
WINDOW_SECONDS = 20 * 60  # (council W1 Q3: a Pi Zero can take most of systemd's 180 s start timeout per try)
HEALTHY_SECONDS = 120     # up this long after the panel came on, showing frames: the start worked (council W1 Q3)
RECHECK_SECONDS = 30      # not showing frames then: look again this much later
FRAMES = 50               # frames shown before a start can count as healthy (bongo/__main__.py PLAYED)
FRESH = 60                # seconds: the player's last sign of life must be this recent
SAFE_CLOCK = {"module": "clock", "style": "big", "seconds": 60}   # all a safe start plays (council W1 Q2)

_lock = threading.RLock()   # one reader or writer of the file at a time (RLock: the SIGTERM handler runs on the main thread)
_run: dict = {"data": None, "mine": None, "ready": False, "terminated": False}   # this run's try
_safe: list[dict] = []      # this run's safe start (the file's record), while it lasts


def _state(data: Path) -> dict:
    """What the file says: {"boot", "tries": [monotonic seconds], "safe": {...} | None}. Damaged or missing: empty."""
    try:
        said = json.loads((Path(data) / FILE).read_text())
    except (OSError, ValueError):
        said = None
    if not isinstance(said, dict):
        said = {}
    tries = said.get("tries")
    tries = [t for t in tries if isinstance(t, (int, float)) and not isinstance(t, bool)] if isinstance(tries, list) else []
    safe = said.get("safe") if isinstance(said.get("safe"), dict) else None
    return {"boot": said.get("boot") if isinstance(said.get("boot"), str) else None, "tries": tries, "safe": safe}


def _write(data: Path, state: dict) -> bool:
    try:
        Path(data).mkdir(parents=True, exist_ok=True)
        durable.write_text(Path(data) / FILE, json.dumps(state))
        return True
    except OSError as error:
        log.warning("%s", LOG["not_noted"].format(error=error))
        return False


def _unlink(data: Path) -> bool:
    try:
        (Path(data) / FILE).unlink(missing_ok=True)
        return True
    except OSError as error:
        log.warning("%s", LOG["not_cleared"].format(error=error))
        return False


def config_mark(path: Path) -> str:
    """What the saved config is, to tell when it changes (its bytes' hash; "" when there is none)."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


def current() -> dict | None:
    """This run's safe start ({"since": epoch seconds, "failed"}), or None (a normal start, or it has ended)."""
    with _lock:
        return {"since": _safe[0].get("since"), "failed": _safe[0].get("failed")} if _safe else None


def begin(data: Path, config_path: Path, boot: str | None) -> dict | None:
    """Called once as the display starts, before anything that can fail: note this try, and say whether this is a
    safe start (``current()``) or not (None). Never raises."""
    try:
        with _lock:
            return _begin(Path(data), Path(config_path), boot, time.monotonic(), time.time())
    except Exception:  # noqa: BLE001 - this can't be what stops the display starting
        log.warning("%s", LOG["not_checked"], exc_info=True)
        return None


def _begin(data: Path, config_path: Path, boot: str | None, now: float, wall: float) -> dict | None:
    from bongo import __version__
    state = _state(data)
    same_boot = boot is not None and state["boot"] == boot
    mark = config_mark(config_path)
    safe = state["safe"]
    if safe is not None:
        if safe.get("config") != mark:
            log.warning("%s", LOG["safe_left_saved"])
            safe, same_boot = None, False          # (and the count starts again)
        elif safe.get("version") != __version__:
            log.warning("%s", LOG["safe_left_update"])
            safe, same_boot = None, False
        elif boot is None or safe.get("boot") != boot:
            log.warning("%s", LOG["safe_left_reboot"])
            safe = None
    tries = [t for t in state["tries"] if 0 <= now - t <= WINDOW_SECONDS] if same_boot else []
    failed = len(tries)
    if safe is None and boot is not None and failed >= TRIES:
        safe = {"boot": boot, "config": mark, "version": __version__, "since": round(wall), "failed": failed}
        log.error("%s", LOG["safe"].format(failed=failed, minutes=WINDOW_SECONDS // 60, file=config_path.name))
    elif safe is not None:
        log.error("%s", LOG["safe_again"])
    _run.update(data=data, mine=now, ready=False, terminated=False)
    _write(data, {"boot": boot, "tries": (tries + [now])[-(TRIES * 4):], "safe": safe})
    _safe[:] = [safe] if safe else []
    return current()


def ready() -> None:
    """The panel is up (said next to systemd's READY=1): from now a SIGTERM is a stop on purpose."""
    _run["ready"] = True


def take_back() -> None:
    """This run was stopped on purpose: its try didn't fail. The others stay, and so does a safe start. Never raises."""
    with _lock:
        data, mine = _run["data"], _run["mine"]
        if data is None or mine is None:
            return
        _run["mine"] = None
        state = _state(data)
        tries = [t for t in state["tries"] if t != mine]
        if not tries and state["safe"] is None:
            _unlink(data)
        elif tries != state["tries"]:
            _write(data, {**state, "tries": tries})


def on_sigterm(signum, frame) -> None:
    """The SIGTERM handler: systemctl stop/restart, an update, Restart in the dashboard. Once the panel is up that is a
    stop on purpose (the try is taken back); before, it is how systemd ends a start that hangs, so the try stays. Then
    the display stops as Ctrl+C does (the panel is cleared and exit handlers run)."""
    _run["terminated"] = True
    if _run["ready"]:
        take_back()
    raise KeyboardInterrupt


def interrupted() -> None:
    """A KeyboardInterrupt ended the run: Ctrl+C (on purpose: the try is taken back), or SIGTERM (``on_sigterm`` has
    already decided)."""
    if not _run["terminated"]:
        take_back()


def _forget_tries(data: Path) -> None:
    with _lock:
        state = _state(data)
        if state["safe"] is None:
            _unlink(data)
        elif state["tries"]:
            _write(data, {**state, "tries": []})
        _run["mine"] = None


def leave(data: Path, why: str = "asked") -> bool:
    """End this run's safe start: "Use my settings again" was pressed (``why`` "asked"), or the config was changed
    ("saved"). The file goes (the count starts again). False when this isn't a safe start, or the file can't go (the
    safe start then goes on). Never raises."""
    with _lock:
        if not _safe or not _unlink(data):
            return False
        _safe.clear()
        _run["mine"] = None
        log.warning("%s", LOG["safe_left_asked"] if why == "asked" else LOG["safe_left_saved"])
        return True


def reloaded(data: Path, config_path: Path, asked: bool) -> bool:
    """The player is about to start again (bongo/__main__.py ``keep_playing``). ``asked``: a reload was requested (a save,
    an imported module updated...). True when it should load the saved config; False to keep playing what it has (a
    safe start whose settings haven't changed, or a config that failed with nothing asked)."""
    with _lock:
        if not _safe:
            if asked:
                _forget_tries(data)   # (a change from the dashboard: the count starts again)
            return asked
        if asked and config_mark(config_path) != _safe[0].get("config"):
            return leave(data, "saved")
        return False


class Healthy:
    """Empties the count once the display has stayed up ``HEALTHY_SECONDS`` after its panel came on and its player is
    showing frames: at least ``FRAMES`` of them, more since the last look, and a sign of life in the last ``FRESH``
    seconds (a player stuck on its first frame is ended by the watchdog at 180 s: that is a failed try). Otherwise it
    looks again ``RECHECK_SECONDS`` later. A safe start stays one."""

    def __init__(self, data: Path, live):
        self.data, self.live = Path(data), live
        self.seen = -1

    def start(self, seconds: float = HEALTHY_SECONDS) -> None:
        timer = threading.Timer(seconds, self.check)
        timer.daemon = True
        timer.start()

    def check(self) -> None:
        shown = self.live.shown
        playing = shown >= FRAMES and shown > self.seen and time.monotonic() - self.live.beat_at < FRESH
        self.seen = shown
        if playing:
            _forget_tries(self.data)
        else:
            self.start(RECHECK_SECONDS)


# -- what a safe start plays ---------------------------------------------------------------------------------------------

_COUNTRY = re.compile(r"[A-Z]{2}")
_ADAPTER = re.compile(r"[A-Za-z0-9_.-]{0,15}")
_HOST = re.compile(r"[A-Za-z0-9._:-]{1,253}")
_FLAGS = ("offline_mode", "offline_retry", "wifi_once", "panel_status")


def safe_config(config_path: Path) -> dict:
    """The settings a safe start plays (council W1 Q5): the defaults, with the device's own panel settings (the ones
    that last worked, else the config's, else the defaults), safe area, the dashboard's address (host, port, plain
    http on port 80), time zone and Wi-Fi/offline settings, each kept only if it is sound; just the big clock in the
    playlist. The dashboard is always on in a safe start: "Use my settings again" lives there. Never raises."""
    from bongo import config as cfg
    from bongo import panelguard

    config_path = Path(config_path)
    config = copy.deepcopy(cfg.DEFAULTS)
    config["playlist"] = [dict(SAFE_CLOCK)]
    try:
        real = cfg.load(config_path)
    except Exception:  # noqa: BLE001 - (load never raises; belt and braces)
        real = {}
    try:
        good = cfg._read(config_path.parent / panelguard.GOOD)
    except Exception:  # noqa: BLE001
        good = None
    for panel in ([panelguard.snapshot(good)] if good else []) + [real.get("panel")]:
        if not isinstance(panel, dict):
            continue
        trial = {**config, "panel": cfg.merge_panel(cfg.DEFAULTS["panel"], panel)}   # (a PWM key at None: unset, the library's own)
        try:
            if not [p for p in cfg.validate(trial, {}) if p.startswith(("panel:", "panel."))]:
                config["panel"] = trial["panel"]
                break
        except Exception:  # noqa: BLE001 - a panel section that can't even be checked: the next one
            continue
    config["panel"]["brightness"] = cfg.DEFAULTS["panel"]["brightness"]
    area = real.get("safe_area")
    if isinstance(area, dict):
        try:
            cfg.safe_area({**config, "safe_area": {**config["safe_area"], **area}})
            config["safe_area"] = {**config["safe_area"], **area}
        except Exception:  # noqa: BLE001 - margins that don't fit this panel: none
            pass
    web = real.get("web") if isinstance(real.get("web"), dict) else {}
    port, host = web.get("port"), web.get("host")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        config["web"]["port"] = port
    if isinstance(host, str) and _HOST.fullmatch(host):
        config["web"]["host"] = host
    if isinstance(web.get("port80"), bool):
        config["web"]["port80"] = web["port80"]
    for key in _FLAGS:
        if isinstance(real.get(key), bool):
            config[key] = real[key]
    if isinstance(real.get("wifi_country"), str) and _COUNTRY.fullmatch(real["wifi_country"]):
        config["wifi_country"] = real["wifi_country"]
    if isinstance(real.get("wifi_adapter"), str) and _ADAPTER.fullmatch(real["wifi_adapter"]):
        config["wifi_adapter"] = real["wifi_adapter"]
    if isinstance(real.get("timezone"), str):
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(real["timezone"])
            config["timezone"] = real["timezone"]
        except Exception:  # noqa: BLE001 - a time zone that can't be read: the Pi's own
            pass
    return config
