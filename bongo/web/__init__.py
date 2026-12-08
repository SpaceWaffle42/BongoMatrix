"""Dashboard: a JSON API over the live player plus a static single-page app.

Everything except pairing needs a paired browser (cookie). State-changing requests must be
JSON, and the cookie is SameSite=Strict, so other sites can't drive the panel.
"""
from __future__ import annotations

import base64
import collections
import datetime as dt
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

from bongo import version_label
from bongo import animator, config as cfg, logo, net, netname, pets, sprite_preview, update
from bongo import addons, events, media, pages, places, popups, private, standins, notices, timesync
from bongo import crashloop
from bongo import health as pi_health   # (not "health": the dashboard has its own /api/health)
from bongo import fonts as font_tools
from bongo.fonts import Fonts, names as font_names, table as font_table
from bongo.module import Context
from bongo.pairing import SWAP_SECONDS, CodeShowing, Full
from bongo.colourtest import ColourTest
from bongo.player import Entry
from bongo.schema import describe

STATIC = Path(__file__).with_name("static")
ATTRIBUTION = Path(__file__).resolve().parents[2] / "resources" / "media" / "attribution"
ATTRIBUTION_FILES = ("openweather_logo.webp",)
HARDWARE = ("rows", "cols", "hardware_mapping", "gpio_slowdown", "chain_length", "parallel", "limit_refresh", "rgb_sequence",
            *cfg.PANEL_OPTIONAL)  # panel keys fixed until a restart
COOKIE = "bongo_device"
SWAP_COOKIE = "bongo_swap"   # a browser at a full Matrix making room for itself (bongo/pairing.py, Full): /api/pair only
YEAR = 365 * 86400


class LogBuffer(logging.Handler):
    """Keeps the last few hundred log records for the Logs page. What imported modules print or log themselves
    (bongo/sandbox/modlog.py, ``module_output``) is kept apart: each module's newest ``each`` lines, and ``output`` lines
    for all of them together, the module with the most giving way first. So a chatty module can't push the Matrix's
    own lines out, nor another module's few (its one useful error). ``all`` is everything, oldest first. A line about
    an imported module has its id as its ``source`` and in ``module``."""

    def __init__(self, size=500, output=300, each=100):
        super().__init__(level=logging.DEBUG)
        self.records: collections.deque = collections.deque(maxlen=size)
        self.most_output, self.each = output, each
        self.by_module: dict[str, collections.deque] = {}
        self.lock_rows = threading.Lock()

    def emit(self, record):
        from bongo.sandbox.modlog import module_of
        row = {
            "t": record.created, "level": record.levelname, "source": record.name.rsplit(".", 1)[-1],
            "message": re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", record.getMessage()),   # no terminal colour codes
            "trace": record.exc_text or (self.formatter.formatException(record.exc_info) if record.exc_info and self.formatter else
                     (logging.Formatter().formatException(record.exc_info) if record.exc_info else "")),   # (exc_text: secrets blanked, standins)
        }
        module = module_of(record.name)
        if module:
            row["source"] = row["module"] = module
        if not (module and getattr(record, "module_output", False)):
            self.records.append(row)
            return
        with self.lock_rows:
            self.by_module.setdefault(module, collections.deque(maxlen=self.each)).append(row)
            while sum(len(d) for d in self.by_module.values()) > self.most_output:
                biggest = max(self.by_module, key=lambda k: len(self.by_module[k]))
                self.by_module[biggest].popleft()

    @property
    def output(self) -> list:
        """Every module's own lines kept, oldest first."""
        with self.lock_rows:
            return sorted((r for d in self.by_module.values() for r in d), key=lambda r: r["t"])

    def all(self) -> list:
        return sorted([*self.records, *self.output], key=lambda r: r["t"])


PANEL_PINS = ("hardware_mapping", "rows", "parallel")   # the panel keys that decide which GPIO pins the panel takes


def assigned_pins() -> list:
    """The pins and addresses given to imported modules' hardware (``abilities.STORE.assignments()``, hardware step 4),
    as bongo.hardware.rules takes them. A store that can't be read is logged and counts as none assigned, as does an
    odd answer: the hardware helper checks every assignment against the panel again before it touches a pin
    (step 7), so a clash missed here still gives no pin."""
    from bongo import abilities
    read = getattr(getattr(abilities, "STORE", None), "assignments", None)
    if not callable(read):
        return []
    try:
        got = read()
    except Exception:   # noqa: BLE001
        logging.getLogger("bongo.hardware").warning("couldn't read the pins given to modules", exc_info=True)
        return []
    return [a for a in got if isinstance(a, dict)] if isinstance(got, (list, tuple)) else []


def panel_clash_problems(current: dict, merged: dict) -> list:
    """Why a save that changes the panel's wiring, size or parallel chains is refused: a pin given to a module's
    hardware would then be one the panel uses (or no GPIO would be left). Only clashes the save brings in count, and
    only with Settings > Device > Hardware on: off, nothing of the hardware support runs or is imported here. A save
    that switches Hardware on brings in every clash there is (one made while it was off, say), so it is refused too."""
    if not cfg.hardware_enabled(merged):
        return []
    switching_on = not cfg.hardware_enabled(current)
    defaults = {**cfg.DEFAULTS["panel"], "parallel": 1}
    old = {**defaults, **(current.get("panel") or {})}
    new = {**defaults, **(merged.get("panel") or {})}
    if not switching_on and all(old.get(k) == new.get(k) for k in PANEL_PINS):
        return []
    assigned = assigned_pins()
    if not assigned:
        return []
    from bongo.hardware import rules   # (pure: opens no device)

    def clashes(panel):
        return rules.panel_clashes(assigned, panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel"))
    before = set() if switching_on else {(c.module, c.name, c.pin) for c in clashes(old)}
    names = {a.get("module"): a.get("module_name") or a.get("module") for a in assigned}
    labels = device_labels()
    what = "hardware: can't switch it on" if switching_on else "panel: can't change it"
    return [f"{what} while GPIO{c.pin} is given to “{labels.get((c.module, c.name)) or c.name}” in "
            f"{names.get(c.module) or c.module}: {flat(c.reason)}. Clear that pin in the module's settings first."
            for c in clashes(new) if (c.module, c.name, c.pin) not in before]


def flat(reason: str) -> str:
    """The rules' reason without brackets of its own: "...wiring, hardware mapping: regular" (said inside a sentence)."""
    return re.sub(r" ?[(]([^()]*)[)]", r", \1", str(reason)).rstrip(".")


def device_labels() -> dict:
    """{(module id, device name): its label} for every installed module's buttons, inputs and I2C devices."""
    from bongo import abilities
    try:
        return {(k, f["name"][len(abilities.HW):]): f["label"] for k, info in addons.installed().items() if isinstance(info, dict)
                for f in abilities.hardware_fields(info.get("abilities") or {})}
    except Exception:   # noqa: BLE001 - a damaged install list: the code names are said instead
        logging.getLogger("bongo.hardware").warning("couldn't read the modules' device names", exc_info=True)
        return {}


def media_uses(config: dict):
    """(where, file) for every media file the config refers to, so in-use files aren't deleted."""
    for i, e in enumerate(config.get("playlist") or []):
        if isinstance(e, dict) and e.get("module") == "media":
            yield f"playlist entry {i + 1}", (e.get("settings") or {}).get("file")
    for screen in ("splash", "sleep"):
        for file in ((config.get(screen) or {}).get("sources") or []):
            yield f"the {screen} screen", file
    if boot := (config.get("splash") or {}).get("boot"):
        yield "the boot screen", boot


def static_build() -> str:
    """A short mark for the dashboard's own files (names, sizes, when they changed): different after an update."""
    mark = hashlib.sha1()
    for path in sorted(p for p in STATIC.rglob("*") if p.is_file()):
        stat = path.stat()
        mark.update(f"{path.relative_to(STATIC)}:{stat.st_size}:{stat.st_mtime_ns};".encode())
    return mark.hexdigest()[:12]


def _entries(config: dict):
    for i, e in enumerate(config.get("playlist") or []):
        if isinstance(e, dict):
            yield f"playlist[{i}]", e


def verify_new(current: dict, merged: dict, modules: dict) -> list[str]:
    """Run modules' slow checks (e.g. "is this really an RSS feed?") on entries whose settings are
    new in this save. Unchanged entries aren't re-checked, so a feed being down for a while
    doesn't stop you saving something else. A module with ``verify_parts`` is asked only about the
    parts (its feeds' addresses) that no screen of its in the saved config has: changing anything
    else about a screen checks nothing, and a part accepted before is never checked again."""
    key_of = lambda e: (e.get("module"), e.get("style"), json.dumps(e.get("settings") or {}, sort_keys=True))
    seen = {key_of(e) for _, e in _entries(current)}
    accepted: dict[str, set] = {}   # module id -> the parts its screens in the saved config have

    def had(module) -> set:
        if module.id not in accepted:
            parts = accepted[module.id] = set()
            for _, e in _entries(current):
                if e.get("module") == module.id:
                    try:
                        parts.update(module.verify_parts(module.settings_for(e.get("style"), e.get("settings") or {})))
                    except (ValueError, TypeError):   # a saved screen that's wrong already: nothing of it counts
                        pass
        return accepted[module.id]
    jobs = {}
    for where, e in _entries(merged):
        module = modules.get(e.get("module"))
        key = key_of(e)
        if module and module.verify and key not in seen and key not in jobs.values():
            jobs[where] = key
    problems = []
    for where, (mid, style, settings) in jobs.items():
        module = modules[mid]
        merged_settings = module.settings_for(style, json.loads(settings))   # (its style: a setting only it has)
        if module.verify_parts:
            new = [p for p in dict.fromkeys(module.verify_parts(merged_settings)) if p not in had(module)]
            had(module).update(new)   # (the same new part on two screens is checked once)
            problems += [f"{where}: {p}" for p in module.verify(merged_settings, new)] if new else []
        else:
            problems += [f"{where}: {p}" for p in module.verify(merged_settings)]
    return problems


def create_app(*, modules, live, pairing, config_path, logs: LogBuffer | None = None,
               fonts=None, started=None, network=None, hub=None, playdates=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024  # a whole config is a few KB
    logs = logs or LogBuffer()
    started = started or time.time()
    build = static_build()
    render_lock = threading.Lock()  # preview styles are cached and keep state between frames
    save_lock = threading.Lock()    # read, change and write the config one save at a time, so none is lost
    # the panel driver reads these once when it starts; a saved change waits for a restart
    # (a safe start drives the panel settings that last worked: bongo/crashloop.py)
    running_panel = dict((crashloop.safe_config(config_path) if crashloop.current() else cfg.load(config_path))["panel"])

    def restart_needed(config) -> bool:
        same = {"rgb_sequence": "RGB"}   # (what a config that never set it runs with)
        return any(config["panel"].get(k, same.get(k)) != running_panel.get(k, same.get(k)) for k in HARDWARE)
    from bongo.sandbox import background   # imported modules' background tasks, and the controls they may use
    background.attach(live, modules, lambda: cfg.load(config_path))
    last_show: dict[str, float] = {}   # address -> when it last asked for the PIN (browsers that aren't paired)
    live.mask = lambda entry: standins.mask_entry(entry, modules)   # what's playing, as a browser may see it (live.status)

    def body() -> dict:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400, "send a JSON object")
        return data

    def number(value, low, high, name):
        try:
            value = float(value)
        except (TypeError, ValueError):
            abort(400, f"{name} must be a number")
        if not math.isfinite(value):
            abort(400, f"{name} must be a number")
        return max(low, min(high, value))

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description if error.code < 500 else "server error"), error.code

    @app.errorhandler(OSError)
    def disk(error):
        import errno
        if error.errno not in (errno.ENOSPC, errno.EDQUOT, errno.EROFS):
            return crash(error)
        logging.getLogger("bongo.web").error("couldn't write to the SD card: %s (%s)", error, request.path)
        full = error.errno != errno.EROFS
        return jsonify(error="The Matrix's SD card is full, so that couldn't be saved. Delete some media (Settings > Media) and try again."
                       if full else "The Matrix's SD card can't be written to just now, so that couldn't be saved."), 507

    @app.errorhandler(Exception)
    def crash(error):
        logging.getLogger("bongo.web").exception("dashboard request failed: %s", request.path)
        return jsonify(error="Something went wrong on the Matrix; see Logs."), 500

    tidy_failed = []

    def load():
        config = cfg.load(config_path)
        try:
            cfg.tidy(config, modules, config_path)  # an older build's settings never block a save (and a stray secret leaves the file)
        except Exception:   # (a setting tidy can't read must not make every request a 500: carry on with the config as it is)
            if not tidy_failed:
                tidy_failed.append(True)
                logging.getLogger("bongo.web").exception("tidying the saved settings failed; using them as they are")
        return config

    # -- auth -----------------------------------------------------------------------------
    @app.before_request
    def guard():
        path = request.path
        if not path.startswith("/api/"):
            return None
        upload = request.method == "POST" and path in ("/api/media", "/api/animator/import", "/api/addons/upload")
        if upload and request.headers.get("X-Bongo-Upload") != "1":
            abort(415)  # a custom header: a cross-site form can't set it, and fetch would need CORS
        if request.method not in ("GET", "HEAD") and not upload and not request.is_json:
            abort(415)  # cross-site forms can't send JSON, so this is the CSRF check
        if path.startswith("/api/pair"):
            return None
        if path == "/api/playdates/prove" and request.method == "POST":
            return None   # another Matrix showing it's the one linked (bongo/playdates.py): proves, reveals nothing
        if path.startswith("/api/setup") and setup_client():
            return None
        if request.method in ("GET", "HEAD") and (path.startswith("/api/public") or path in ("/api/hub", "/api/health")):
            return None   # read-only, nothing private: the hub page, other Matrices and the updater read these
        device = pairing.check(request.cookies.get(COOKIE))
        if device is None:
            return jsonify(error="not paired"), 401
        # another Matrix of the household (bongo/playdates.py): its token is good for the playdate calls only, and
        # those calls are good for nothing but another Matrix
        if (device.get("scope") == "matrix") != path.startswith("/api/playdates/peer/"):
            return jsonify(error="not for this device"), 403
        return None

    @app.post("/api/pair/show")
    def pair_show():
        device = pairing.check(request.cookies.get(COOKIE))
        paired = device is not None and device.get("scope") != "matrix"   # (another Matrix waits like a stranger)
        if not paired:   # each address has its own 5 s between asks, and a paired browser none: a stranger asking
            who, now = request.remote_addr or "", time.time()   # over and over can't make the owner wait
            if now - last_show.get(who, 0.0) < 5:
                abort(429, "Wait a moment before asking again.")
            if len(last_show) > 200:
                last_show.clear()
            last_show[who] = now
        try:   # (a code to remove a device is up: a stranger waits; a paired browser ends that removal, bongo/pairing.py)
            wait = pairing.show_pin(paired=paired)
        except CodeShowing as busy:
            abort(429, str(busy))
        if wait:   # shown again and again with nobody pairing: the panel gets a rest (bongo/pairing.py)
            minutes = math.ceil(wait / 60)
            abort(429, f"The PIN has been shown several times and nobody paired. Try again in {minutes} minute{'s' if minutes > 1 else ''}.")
        return jsonify(ok=True, seconds=120)

    @app.post("/api/pair")
    def pair():
        data = body()
        try:
            token = pairing.pair(str(data.get("pin", ""))[:12], str(data.get("name", "")), request.remote_addr or "",
                                 matrix=data.get("matrix") is True)
        except Full as full:   # the right PIN, but no room: this browser may remove the device used least recently
            response = jsonify(error=str(full), full=full.offer, seconds=SWAP_SECONDS)
            response.set_cookie(SWAP_COOKIE, full.ticket, max_age=SWAP_SECONDS, httponly=True, samesite="Strict", path="/api/pair")
            return response, 403
        except PermissionError as error:
            return jsonify(error=str(error)), 403
        response = jsonify(ok=True)
        response.set_cookie(COOKIE, token, max_age=YEAR, httponly=True, samesite="Strict")
        return response

    # -- a full Matrix: remove the device used least recently, confirmed by a code on the panel (bongo/pairing.py) --
    def swap_done(response):
        response.delete_cookie(SWAP_COOKIE, path="/api/pair", httponly=True, samesite="Strict")
        return response

    @app.post("/api/pair/replace/show")
    def pair_replace_show():
        body()
        try:
            seconds = pairing.show_code(request.cookies.get(SWAP_COOKIE))
        except PermissionError as error:
            return jsonify(error=str(error)), 403
        return jsonify(ok=True, seconds=round(seconds))

    @app.post("/api/pair/replace")
    def pair_replace():
        data = body()
        try:
            token, removed = pairing.replace(str(data.get("code", ""))[:12], request.cookies.get(SWAP_COOKIE),
                                             str(data.get("name", "")), request.remote_addr or "")
        except PermissionError as error:
            return jsonify(error=str(error)), 403
        if removed:
            unpaired(removed, "to make room for a new device")
        response = jsonify(ok=True, removed=removed["name"] if removed else None)
        response.set_cookie(COOKIE, token, max_age=YEAR, httponly=True, samesite="Strict")
        return swap_done(response)

    @app.post("/api/pair/replace/cancel")
    def pair_replace_cancel():
        body()
        return swap_done(jsonify(ok=pairing.cancel_swap(request.cookies.get(SWAP_COOKIE))))

    def unpaired(device: dict, why: str) -> None:
        """A device was unpaired (Settings > Paired devices, or removed to make room): what it had open ends now. The
        unpairing is saved already, so tidying up after it never fails the request (it is logged, names only)."""
        log = logging.getLogger("bongo.pairing")
        name = device.get("name") or "a device"
        # each on its own, the hub first: one failing never leaves the other undone, and an unpaired device must
        # never keep a module page open
        try:
            pages.HUB.shut_device(device["id"])   # (any module page it has open closes now)
        except Exception as error:
            log.warning("unpaired %s, but closing its module pages failed (%s)", name, type(error).__name__)
        try:
            live.preview.unpaired(device["id"])   # (and its Preview on the panel, if any, ends now: not 30 s from now)
        except Exception as error:
            log.warning("unpaired %s, but ending its Preview failed (%s)", name, type(error).__name__)
        log.info("unpaired %s %s", name, why)

    @app.get("/api/pair/status")
    def pair_status():
        device = pairing.check(request.cookies.get(COOKIE))
        return jsonify(paired=device is not None and device.get("scope") != "matrix")

    @app.get("/api/health")
    def health():
        # asked by the updater on this device after it restarts the display; nothing private in it. A safe start
        # (bongo/crashloop.py) is not a good start: a new version that only runs on the defaults is rolled back
        return jsonify({**live.health(), "safe_start": crashloop.current() is not None})

    def live_status(config) -> dict:
        """``live.status()`` and ``brightness_ends``: when a brightness set by hand ends, by the Matrix's own clock
        ("16:07", put into words where the card's sunrise and sunset are: bongo.daylight.clock), or None."""
        from bongo import daylight
        status, until = live.status(), live.brightness_until
        try:
            ends = daylight.clock(until, cfg.context_factory(config)().now()) if status["brightness_until"] and until else None
        except Exception:   # (a time zone that can't be read: the page shows no time)
            ends = None
        return {**status, "brightness_ends": ends}

    # -- what's on --------------------------------------------------------------------------
    @app.get("/api/state")
    def state():
        config = load()
        area = cfg.safe_area(config)
        # clock: the Matrix's own time (its time zone, not the phone's), for "Not now · next 20:00" on the playlist
        return jsonify(live=live_status(config), panel={"width": area.panel_width, "height": area.panel_height},
                       clock=cfg.context_factory(config)().now().strftime("%H:%M"),
                       now=(lambda t: (t if t.tzinfo else t.astimezone()).isoformat(timespec="milliseconds"))(   # ...to the second,
                           cfg.context_factory(config)().now()),                    # with its offset, for Sleep now
                       safe_area=dict(zip(("top", "right", "bottom", "left"), area.margins)),
                       uptime=round(time.time() - started), name=config.get("name", "Bongo Matrix"),
                       build=build,   # the pages as they are now: a tab left open across an update sees it change
                       pet_kinds=pets.kinds(), network=network_info(config), trouble=troubles(),
                       # the SD card's space and how this start came about (Settings > Device, Logs, Now)
                       storage=card_space(), last_start=events.summary(Path(config_path).parent),
                       # safe start (bongo/crashloop.py), power and heat (bongo/health.py): their notes, words from bongo/notices.py
                       **resilience(),
                       # {"sleep" | "brightness": a module's name}: the one in force now was set by that module
                       set_by=background.CONTROLS.set_by() if background.CONTROLS else {},
                       time=timesync.CLOCK.state())   # whether the Matrix's clock is set (Now: "Set the time from this phone")

    def resilience() -> dict:
        return {"notices": notices.dashboard(crashloop.current(), pi_health.status()),
                "status_switch": {"label": notices.SWITCH_LABEL, "help": notices.SWITCH_HELP}}

    def dimmed_unset(config) -> bool:
        """The clock isn't set and the brightness goes by the time: the panel runs dimmed (bongo/schedule.py)."""
        try:
            from bongo.schedule import Schedule
            return not timesync.confirmed() and Schedule.from_config(config).dims_unset()
        except Exception:   # (a line on the hub: never a reason for it to fail)
            return False

    def card_space() -> dict | None:
        try:
            return media.storage()
        except OSError:
            return None

    def troubles() -> dict:
        """What stops a module's screens showing anything (Module.trouble), by module: the dashboard says it on them."""
        out = {}
        for mid, module in list(modules.items()):
            try:
                said = module.trouble() if getattr(module, "trouble", None) else None
            except Exception:   # a broken check mustn't break the dashboard
                logging.getLogger("bongo.web").exception("%s: trouble failed", mid)
                said = None
            if said:
                out[mid] = str(said)
        return out

    # -- the public card and the hub (bongo/hub.py): read-only, open to the local network ------------
    @app.get("/api/public")
    def public_card():
        """What the hub shows for this Matrix: never settings, feeds or messages."""
        from bongo import __version__
        from bongo.hub import label
        config = load()
        status = live.status()
        entry = status.get("entry") or {}
        warnings = []
        if network is not None and network.status.state in ("connecting", "setup", "joining"):
            warnings.append({"connecting": "Looking for its Wi-Fi", "setup": "Wi-Fi setup is open",
                             "joining": "Joining a Wi-Fi network"}[network.status.state])
        warnings += notices.hub(crashloop.current())   # a safe start (power and heat stay on its own pages)
        picture = config["web"].get("hub_picture", True) is not False
        if picture and live.frame_png(public=True) is None:
            warnings.append("No picture yet")
        if not crashloop.current() and dimmed_unset(config):   # (a safe start runs at 80, not dimmed)
            warnings.append(notices.DASHBOARD["hub_dimmed"])
        return jsonify(id=netname.mac_suffix(), name=config.get("name") or netname.DEFAULT_NAME, version=__version__, label=version_label(update.source(config)[1]),
                       **software(config),   # which build, and whether a newer one is ready: for the hub's Update… button
                       playing=label(entry["module"], entry.get("style")) if entry.get("module") else None,
                       paused=status.get("paused", False), sleeping=bool(status.get("asleep")),
                       uptime=round(time.time() - started), warnings=warnings, picture=picture,
                       badge=logo.badge_colour(config["web"].get("badge"), netname.mac_suffix()),
                       panel={"width": cfg.safe_area(config).panel_width, "height": cfg.safe_area(config).panel_height})

    software_failed = []

    def software(config) -> dict:
        """The build and "an update is ready" for the public card: only what the Matrix already knows from its
        own daily look (bongo/update.py); the hub asking never makes it look. Left out if it can't be read."""
        try:
            return update.public(config, Path(config_path).parent)
        except Exception as error:   # the card matters more than this line on it
            if not software_failed:
                software_failed.append(1)
                logging.getLogger("bongo.update").warning("couldn't tell the hub about updates: %s", update.logged(error))
            return {}

    @app.get("/api/public/frame.png")
    def public_frame():
        if load()["web"].get("hub_picture", True) is False:
            abort(404)                       # Settings > Device: picture off for the hub
        png = live.frame_png(public=True)   # never the PIN, the setup password or the address screen
        if png is None:
            abort(404)
        # (no "Access-Control-Allow-Origin": the hub's <img> needs none, and with it any web page open on this network
        # could read the picture's pixels, which can hold a pushed message)
        return send_file(io.BytesIO(png), mimetype="image/png", max_age=0)

    @app.get("/api/hub")
    def hub_listing():
        if hub is None:
            return jsonify(hub=False, leader=None, newest="", matrices=[], available=False)
        return jsonify(available=True, **hub.listing())

    def network_info(config):
        suffix = netname.mac_suffix()
        return {"host": netname.host_name(config.get("name"), suffix), "suffix": suffix,
                "address": netname.address(), "default_name": netname.DEFAULT_NAME,
                "auto_badge": logo.badge_colour(None, suffix)}   # its logo colour on the hub when none is picked

    @lru_cache(maxsize=128)
    def face_uri(kind, coat):
        from bongo.modules.pet.art import face  # the pet module's art, loaded only when asked for
        img = face(kind, coat)
        if img is None:
            return None
        out = io.BytesIO()
        img.save(out, "PNG")
        return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()

    @app.get("/api/pets")
    def pet_catalogue():
        """The animals there's art for and their coats, each with a little picture for the picker: the animal
        (``group``: the dog's shapes are one animal), then its shapes, then each shape's colours. ``rooms``: the room
        sizes to offer for each animal on this Matrix's panel (pets.room_sizes), drawn in the place each names."""
        area = cfg.safe_area(load())
        panel = (area.panel_width, area.panel_height)
        return jsonify(kinds=[{"kind": k, "title": pets.title(k), "group": pets.group(k),
                               "group_title": pets.title(pets.group(k)), "name": pets.default_name(k),
                               "accessory": pets.accessory(k),
                               "default": pets.default_coat(k), "collars": pets.collars(k),
                               "rooms": pets.room_sizes(k, panel),
                               "face": face_uri(k, pets.default_coat(k)),
                               "coats": [{**c, "shape": pets.shape(c["id"]), "face": face_uri(k, c["id"])}
                                         for c in pets.coat_names(k)]}
                              for k in pets.kinds()])

    @app.get("/api/frame.png")
    def frame():
        # the dashboard's live preview: what's playing, never a covering screen. The PIN in particular
        # must never be on a web page: a browser already paired on another address (http://10.0.0.4
        # vs http://kitchen-matrix.local are separate sites) would otherwise show it while pairing
        png = live.frame_png(public=True)
        if png is None:
            abort(404)
        return send_file(io.BytesIO(png), mimetype="image/png", max_age=0)

    @app.post("/api/control")
    def control():
        data = body()
        action = data.get("action")
        if action in ("sleep", "wake", "brightness") and background.CONTROLS:   # (set here, by hand: no module did it)
            background.CONTROLS.dashboard_set("brightness" if action == "brightness" else "sleep")
        if action == "next":
            live.skip.set()
        elif action in ("pause", "resume"):
            live.paused = action == "pause"
        elif action == "sleep":
            minutes = number(data.get("minutes", 8 * 60), 1, 7 * 24 * 60, "minutes")
            # a moment in time, not a clock reading: the Pi's own zone may not be the one in the config
            live.sleep_until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)
            live.awake = False
            live.skip.set()
        elif action == "wake":
            live.sleep_until = None
            live.awake = True        # in the sleep hours too: awake until they end (tomorrow night sleeps as usual)
            live.skip.set()
        elif action == "brightness":
            value = data.get("value")
            # by hand: with Follow daylight on it lasts until the next sunrise, sunset or sleep change. The player
            # says when; asked here the same way, so this answer already has it (the Now page says "until 16:07" at once)
            live.set_brightness(None if value is None else int(number(value, 1, 100, "brightness")))
            if value is not None:
                try:
                    from bongo.schedule import Schedule
                    config = load()
                    rule = Schedule.from_config(config)
                    live.held_brightness(cfg.context_factory(config)().now(), rule.next_change if rule.daylight else None)
                except Exception:   # (a config that can't say: the player works it out at its next look)
                    logging.getLogger("bongo.web").exception("couldn't say when the brightness set by hand ends")
        else:
            return jsonify(error=f"unknown action {action!r}"), 400
        return jsonify(live=live_status(load()))

    last_act = {}

    @app.post("/api/act")
    def act():
        """Press one of a module's buttons (``Module.actions``): only while that module is on the panel."""
        data = body()
        wanted, name = data.get("module"), data.get("name")
        module = modules.get(wanted) if isinstance(wanted, str) else None
        if module is None or not isinstance(name, str) or name not in module.actions:
            return jsonify(error="no such button"), 404
        on = live.entry
        if on is None or on.module != module.id:
            return jsonify(error=f"{module.name} isn't on the panel right now"), 409
        at = time.monotonic()
        if at - last_act.get((module.id, name), 0.0) < 0.25 or at - last_act.get(None, 0.0) < 0.1:   # one button held down,
            return jsonify(error="too fast: give it a moment"), 429                                    # or several in turn
        last_act[(module.id, name)] = last_act[None] = at
        live.act(module.id, name)
        return jsonify(ok=True)

    def canvas(data) -> tuple[int, int]:
        """The Animator's canvas size: what the page says it is, else the panel's."""
        area = cfg.safe_area(load())
        width, height = data.get("width", area.panel_width), data.get("height", area.panel_height)
        if isinstance(width, str) and isinstance(height, str) and width.isdigit() and height.isdigit():
            width, height = int(width), int(height)   # an upload's form fields are text
        return animator.side(width, "width"), animator.side(height, "height")

    @app.post("/api/animator")
    def animator_save():
        """Frames from the Animator: saved to the media library as a GIF, or just shown on the
        Matrix for 15 s (``show``) without adding anything to the library."""
        request.max_content_length = 16 * 1024 * 1024
        data = body()
        try:
            width, height = canvas(data)
            made = {}   # how many colours it uses, and whether a GIF's 256 are fewer
            gif = animator.gif(data.get("frames"), width, height, data.get("background", "#000000"),
                               data.get("loop", "loop"), made)
            if data.get("show"):
                name = animator.save_preview(gif, cfg.safe_area(load()), made)   # cut to the safe area, as the guide shows
            else:
                name = animator.save(str(data.get("name", "animation")), gif)
        except ValueError as error:
            return jsonify(error=f"Couldn't make the GIF: {error}."), 422
        if data.get("show"):
            if "media" not in modules:
                return jsonify(error="no media module installed"), 409
            live.push(Entry("media", "pixel", 15, {"file": name}))
            return jsonify(ok=True, name=name, live=live.status(), **made)
        logging.getLogger("bongo.web").info("animation saved: %s", name)
        return jsonify(ok=True, name=name, **made), 201

    # projects: the drawing itself, with its layers, to open again (and what modules draw sprites from)
    @app.get("/api/animator/projects")
    def animator_projects():
        return jsonify(projects=animator.projects())

    @app.get("/api/animator/projects/<name>")
    def animator_project(name):
        try:
            return jsonify(animator.load_project(name))
        except FileNotFoundError:
            abort(404, "no such project")
        except ValueError as error:
            return jsonify(error=f"Couldn't open {name}: {error}."), 422

    @app.put("/api/animator/projects/<name>")
    def animator_project_save(name):
        request.max_content_length = animator.MAX_PROJECT + 64 * 1024
        try:
            saved = animator.save_project({**body(), "name": name})
        except ValueError as error:
            return jsonify(error=f"Couldn't save it: {error}."), 422
        except OSError as error:
            logging.getLogger("bongo.web").warning("animator project not saved: %s", error)
            return jsonify(error="Couldn't save it: the Matrix couldn't write the file (its card may be full)."), 507
        logging.getLogger("bongo.web").info("animator project saved: %s", saved)
        return jsonify(ok=True, name=saved)

    sprite_slot = threading.BoundedSemaphore(1)   # one of these being drawn at a time: they are the costliest thing the Animator asks of a Pi

    @app.post("/api/animator/projects/<name>/where-used")
    def animator_where_used(name):
        """The screens that draw the sprite called ``name``, twice each as small GIFs: with the built-in drawing and
        with the one sent (a project, as for Save; not saved). Drawn for this request only (bongo/sprite_preview.py)."""
        request.max_content_length = animator.MAX_PROJECT + 64 * 1024
        try:
            stem = animator.clean_project_name(name)
            sprite_preview.built_in(stem)
            mine = sprite_preview.drawing(body(), stem)
        except sprite_preview.Unknown:
            return jsonify(error=f"There is no built-in drawing called {name}."), 404
        except ValueError as error:
            return jsonify(error=f"Couldn't read that drawing: {error}."), 422
        if not sprite_slot.acquire(timeout=sprite_preview.SLOT_WAIT):
            return jsonify(error="The Matrix is busy drawing another one; try again in a moment."), 429
        try:
            config = load()
            area = cfg.safe_area(config)
            zone = config.get("timezone") or None
            result = sprite_preview.render(modules, stem, mine, area, fonts=fonts, pet=pets.of(config), home=config.get("location"),
                                           tz=ZoneInfo(zone) if zone else None, calendar=cfg.calendar_look(config))
        finally:
            sprite_slot.release()
        return jsonify(result)

    @app.get("/api/animator/projects/<name>/thumb.png")
    def animator_project_thumb(name):
        try:
            data, rev = animator.thumbnail(name)
        except FileNotFoundError:
            abort(404, "no such project")
        except (ValueError, OSError):
            abort(404, "that project can't be drawn")
        response = send_file(io.BytesIO(data), mimetype="image/png")
        # the list's ?v= is the rev: a picture for the current rev never changes, so the browser keeps it for good
        response.headers["Cache-Control"] = "private, max-age=31536000, immutable" if request.args.get("v") == rev else "private, no-cache"
        response.set_etag(rev)
        return response.make_conditional(request)

    def _copy_to(make):
        """Rename or copy: the new name comes in the body ({"to": ..., "replace": true once the owner has agreed to replace something})."""
        data = body()
        try:
            return jsonify(ok=True, name=make(data.get("to"), data.get("replace") is True))
        except animator.Exists as taken:
            return jsonify(error=f"There's already a drawing called \"{taken.name}\".", exists=taken.kind, name=taken.name), 409
        except PermissionError as error:
            abort(403, str(error))
        except FileNotFoundError:
            abort(404, "no such project")
        except ValueError as error:
            return jsonify(error=f"{str(error)[:1].upper()}{str(error)[1:]}."), 422
        except OSError as error:
            logging.getLogger("bongo.web").warning("animator project not written: %s", error)
            return jsonify(error="The Matrix couldn't write the file (its card may be full)."), 507

    @app.post("/api/animator/projects/<name>/rename")
    def animator_project_rename(name):
        def make(to, replace):
            if not isinstance(to, str):
                raise ValueError("Give it a new name")
            new = animator.rename_project(name, to, replace)
            logging.getLogger("bongo.web").info("animator project renamed: %s to %s", name, new)
            return new
        return _copy_to(make)

    @app.post("/api/animator/projects/<name>/duplicate")
    def animator_project_duplicate(name):
        def make(to, replace):
            if to is not None and not isinstance(to, str):
                raise ValueError("Give it a new name")
            new = animator.duplicate_project(name, to, replace)
            logging.getLogger("bongo.web").info("animator project copied: %s to %s", name, new)
            return new
        return _copy_to(make)

    @app.delete("/api/animator/projects/<name>")
    def animator_project_delete(name):
        try:
            animator.delete_project(name)
        except PermissionError as error:
            abort(403, str(error))
        except (FileNotFoundError, ValueError):
            abort(404, "no such project")
        logging.getLogger("bongo.web").info("animator project deleted: %s", name)
        return jsonify(ok=True)

    # the Matrix's own fonts, for the Animator's text tool
    @app.get("/api/animator/fonts")
    def animator_fonts():
        return jsonify(fonts=font_names((fonts or Fonts()).directory))

    @app.get("/api/animator/fonts/<name>")
    def animator_font(name):
        if name not in font_names((fonts or Fonts()).directory):
            abort(404, "no such font")
        return jsonify(font_table((fonts or Fonts())(name)))

    # -- Wi-Fi (bongo/net.py; only on a Pi where NetworkManager runs) ------------------------------
    def remember(**changes) -> None:
        with save_lock:
            config = load()
            config.update(changes)
            cfg.save(config, config_path)
    if network is not None and hasattr(network, "on_wifi"):   # offline mode: kept in the config
        network.on_wifi = lambda: remember(wifi_once=True)             # it has joined Wi-Fi: offline mode may be chosen
        network.on_offline_off = lambda: remember(offline_mode=False)  # someone came to setup: it's off

    def setup_client() -> bool:
        """A phone on the setup hotspot while setup is open: it may use the setup page unpaired
        (it can't pair: nobody may be near the panel, and the PIN would sit under the setup screens)."""
        if network is None or network.status.state not in ("setup", "joining"):
            return False
        try:
            return ipaddress.ip_address(request.remote_addr or "") in ipaddress.ip_network(net.SETUP_SUBNET)
        except ValueError:
            return False

    @lru_cache(maxsize=1)
    def current_country():
        return net.current_country()   # what Raspberry Pi Imager (or raspi-config) set, asked once

    def adapters_of() -> list:
        """The Wi-Fi adapters (kind, bands, in use) for the setup page and Settings; none if they can't be listed."""
        try:
            return network.adapters() if hasattr(network, "adapters") else []
        except RuntimeError:
            return []

    @app.get("/api/setup")
    def setup_status():
        if network is None:
            return jsonify(managed=False)
        network.used()
        config = load()
        return jsonify(managed=True, **network.status.public(), networks=[vars(n) for n in network.nearby][:20],
                       adapters=adapters_of(), adapter=getattr(network, "adapter", ""),
                       name=config.get("name") or "", default_name=netname.DEFAULT_NAME,
                       country=config.get("wifi_country") or current_country() or "GB", countries=list(net.COUNTRIES))

    @app.post("/api/setup/join")
    def setup_join():
        if network is None:
            return jsonify(error="Wi-Fi isn't managed on this machine."), 409
        sent = body()   # (a list or a bare number is a 400, not a crash)
        ssid, password = str(sent.get("ssid") or ""), str(sent.get("password") or "")
        problem = net.valid_join(ssid, password)
        if problem:
            abort(422, problem)
        country = str(sent.get("country") or "").upper()
        if country and country not in net.COUNTRIES:
            abort(422, "Choose the Wi-Fi country from the list.")
        adapter = sent.get("adapter")   # only when the page's "Advanced: Wi-Fi adapter" was changed ("": automatic)
        was = getattr(network, "adapter", "")
        if adapter is not None:
            adapter = str(adapter)
            if not hasattr(network, "choose_adapter") or not network.choose_adapter(adapter):
                abort(422, "That Wi-Fi adapter isn't on this Matrix.")
        network.used()
        if not network.join(ssid, password, bool(sent.get("hidden")), country):
            if adapter is not None:
                network.adapter = was   # (refused: nothing changes)
            abort(409, "Setup isn't open, or it's already trying a network. Give it a minute.")
        name = str(sent.get("name") or "").strip()[:40]
        if name or country or adapter is not None:   # "Name this Matrix" is the same as Settings > Display name
            with save_lock:
                config = load()
                if name:
                    config["name"] = name
                if country:
                    config["wifi_country"] = country
                if adapter is not None:
                    config["wifi_adapter"] = adapter
                cfg.save(config, config_path)
        logging.getLogger("bongo.net").info("setup page: trying %s", ssid)
        return jsonify(network.status.public()), 202

    @app.post("/api/setup/rescan")
    def setup_rescan():
        if network is None or not network.rescan():
            abort(409, "It can look again only while setup is open.")
        network.used()
        return jsonify(network.status.public()), 202

    @app.get("/api/network")
    def network_status():
        if network is None:
            return jsonify(managed=False)
        scan = []
        if network.status.state != "setup":   # the radio is busy being the hotspot during setup
            try:
                scan = [vars(n) for n in network.scan()][:12]
            except RuntimeError:
                pass
        try:
            saved = network.saved_list()
        except RuntimeError:
            saved = []
        return jsonify(managed=True, **network.status.public(), networks=scan,
                       adapters=adapters_of(), adapter=getattr(network, "adapter", ""),
                       offline_mode=getattr(network, "offline_mode", False), offline_retry=getattr(network, "offline_retry", True),
                       offline_allowed=getattr(network, "wifi_once", False),
                       saved=[n for s in saved for n in s["names"]], saved_networks=saved)

    @app.post("/api/network/offline")
    def network_offline():
        """Settings > Wi-Fi > Allow offline, and Keep trying to reconnect."""
        if network is None or not hasattr(network, "set_offline"):
            return jsonify(error="Wi-Fi isn't managed on this machine."), 409
        data = body()
        mode, retry = data.get("mode"), data.get("retry")
        if not all(v is None or isinstance(v, bool) for v in (mode, retry)) or (mode is None and retry is None):
            abort(422, "mode and retry are true or false.")
        was = (network.offline_mode, network.offline_retry)
        if not network.set_offline(mode, retry):
            abort(409, "Connect to Wi-Fi once first.")
        try:
            remember(**({"offline_mode": mode} if mode is not None else {}), **({"offline_retry": retry} if retry is not None else {}))
        except Exception:
            network.set_offline(*was)   # (not saved: not kept)
            raise
        return jsonify(offline_mode=network.offline_mode, offline_retry=network.offline_retry)

    @app.post("/api/network/adapter")
    def network_adapter():
        """Settings > Wi-Fi > Join with: the adapter used for every network ("" = the one that hears it best)."""
        if network is None or not hasattr(network, "choose_adapter"):
            return jsonify(error="Wi-Fi isn't managed on this machine."), 409
        device = str(body().get("adapter") or "")
        was = network.adapter
        try:
            if not network.choose_adapter(device):
                abort(422, "That Wi-Fi adapter isn't on this Matrix.")
        except RuntimeError:
            abort(409, "The Matrix couldn't check its Wi-Fi adapters just now. Try again.")
        try:
            with save_lock:
                config = load()
                config["wifi_adapter"] = device
                cfg.save(config, config_path)
        except Exception:
            network.adapter = was   # (not saved: not kept)
            raise
        return jsonify(adapter=device)

    @app.post("/api/network/forget")
    def network_forget():
        """Settings > Wi-Fi > Forget: the Matrix deletes a saved network and never joins it again."""
        if network is None:
            return jsonify(error="Wi-Fi isn't managed on this machine."), 409
        ssid = str(body().get("ssid") or "")
        try:
            if not ssid or not network.forget(ssid):
                abort(404, "That network isn't saved on this Matrix.")
        except RuntimeError as error:
            abort(409, str(error) if "setup page" in str(error) else "The Matrix couldn't forget it just now. Try again.")
        logging.getLogger("bongo.net").info("%s forgotten by %s", ssid, (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        return jsonify(network.status.public())

    @app.post("/api/network/setup")
    def network_setup():
        """Settings > Wi-Fi > Reopen setup: the Matrix leaves its network and opens its setup hotspot."""
        if network is None:
            return jsonify(error="Wi-Fi isn't managed on this machine."), 409
        if not network.reopen():
            abort(409, "It's trying a network from the setup page. Give it a minute.")
        logging.getLogger("bongo.net").info("setup reopened by %s", (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        return jsonify(network.status.public())

    @app.post("/api/animator/import")
    def animator_import():
        """A GIF or picture turned into Animator frames to touch up (nothing is saved). ``fit``: ``whole`` (the
        picture fitted inside the canvas) or ``fill`` (covers it, the edges cut off); ``black``: ``empty`` (black
        pixels are left see-through) or ``keep``."""
        request.max_content_length = 8 * 1024 * 1024
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            abort(400, "choose a GIF or picture")
        cut = []   # a note if not every frame came in
        try:
            fit, black = request.form.get("fit", "whole"), request.form.get("black", "empty")
            if fit not in ("whole", "fill") or black not in ("empty", "keep"):
                abort(400, "fit is whole or fill; black is empty or keep")
            frames = animator.frames_from(upload.read(), *canvas(request.form), cut, fill=fit == "fill", black=black == "keep")
        except ValueError as error:
            return jsonify(error=f"Couldn't import {upload.filename}: {error}."), 422
        return jsonify(frames=frames, note=cut[0] if cut else None)

    # -- linked calendars (bongo/calendars.py): their links never leave the Matrix -----------------
    def calendar_list():
        from bongo import calendars
        try:
            import icalendar  # noqa: F401
            import recurring_ical_events  # noqa: F401
            ready = True
        except ImportError:   # an update that added them hasn't installed them yet
            ready = False
        return jsonify(calendars=[calendars.public(f) for f in calendars.load()], ready=ready,
                       colours=list(calendars.COLOURS), most=calendars.MOST_CALENDARS)

    @app.get("/api/calendars")
    def calendars_get():
        return calendar_list()

    @app.post("/api/calendars")
    def calendars_add():
        from bongo import calendars
        try:
            feed = calendars.add(body())
        except calendars.FeedError as error:
            return jsonify(error=f"Couldn't add it: {error}."), 422
        logging.getLogger("bongo.web").info("calendar %s added", feed["name"])
        return calendar_list()

    @app.patch("/api/calendars/<feed_id>")
    def calendars_change(feed_id):
        from bongo import calendars
        try:
            calendars.change(feed_id, body())
        except KeyError:
            abort(404, "no such calendar")
        except calendars.FeedError as error:
            return jsonify(error=f"Couldn't change it: {error}."), 422
        return calendar_list()

    @app.delete("/api/calendars/<feed_id>")
    def calendars_remove(feed_id):
        from bongo import calendars
        if not calendars.remove(feed_id):
            abort(404, "no such calendar")
        return calendar_list()

    @app.get("/api/calendars/upcoming")
    def calendars_upcoming():
        """Settings > Calendars > Coming up: what every Calendar screen will show, with its colours."""
        from bongo.modules.calendar.preview import coming_up
        config = load()
        tz = ZoneInfo(config["timezone"]) if config.get("timezone") else None
        days = number(request.args.get("days", 56), 1, 120, "days")
        return jsonify(coming_up(config, modules, tz, days=int(days)))

    @app.post("/api/calendars/refresh")
    def calendars_refresh():
        from bongo import calendars
        calendars.refresh_all(force=True)   # in the background, one at a time: the list shows them as waiting
        return calendar_list()

    # -- Spotify sign-in (bongo/modules/spotify/account.py) -------------------------------------
    @app.get("/api/spotify")
    def spotify_status():
        from bongo.modules.spotify import account
        return jsonify(connected=account.connected(), redirect=account.REDIRECT)

    @app.post("/api/spotify/start")
    def spotify_start():
        from bongo.modules.spotify import account
        try:
            return jsonify(url=account.start(str(body().get("client_id", ""))))
        except ValueError as error:
            return jsonify(error=str(error)), 422

    @app.post("/api/spotify/finish")
    def spotify_finish():
        from bongo.modules.spotify import account
        try:
            account.finish(str(body().get("url", "")))
        except ValueError as error:
            return jsonify(error=str(error)), 422
        except OSError:
            return jsonify(error="Couldn't reach Spotify from the Matrix; check its internet connection."), 502
        logging.getLogger("bongo.web").info("spotify connected")
        return jsonify(connected=True)

    @app.delete("/api/spotify")
    def spotify_forget():
        from bongo.modules.spotify import account
        account.forget()
        return jsonify(connected=False)

    # -- the OpenWeather API key (bongo/modules/weather/key.py): never sent back, only whether there is one ----
    def weather_status(**more):
        from bongo.modules.weather import data, key
        return jsonify(saved=bool(key.get()), trouble=data.trouble(), **more)

    @app.get("/api/weather")
    def weather_key_status():
        return weather_status()

    @app.put("/api/weather")
    def weather_key_save():
        from bongo.modules.weather import data, key
        new = key.clean(body().get("key", ""))
        if not key.valid(new):
            return jsonify(error="An OpenWeather API key is 32 letters and numbers. Copy it again from My API keys, "
                                 "whole." if new else "Paste your OpenWeather API key first."), 422
        key.save(new)   # (saved even if OpenWeather says no for now: a new key can take up to two hours to work)
        home = load().get("location") or {}
        problems = data.verify(new, home.get("latitude", 51.5074), home.get("longitude", -0.1278))
        logging.getLogger("bongo.web").info("OpenWeather key saved%s", " (not working yet)" if problems else "")
        return weather_status(problems=problems)

    @app.delete("/api/weather")
    def weather_key_forget():
        from bongo.modules.weather import key
        key.forget()
        return weather_status()

    # -- News word filters (bongo/modules/rss/filters.py): what gets through, from the feeds already fetched ----
    @app.post("/api/rss/filtered")
    def rss_filtered():
        """How many of each feed's stories get through its filters, and the headlines left out. A POST so that
        feed addresses and words stay out of URLs; it changes nothing and fetches nothing."""
        from bongo.modules.rss import data
        feeds = body().get("feeds")
        try:
            if isinstance(feeds, list) and len(feeds) > 50:
                raise ValueError("that's too many feeds to count at once")
            data.check_urls({"feeds": feeds})
        except ValueError as error:
            return jsonify(error=str(error)), 422
        return jsonify(data.filtered(feeds))

    @app.post("/api/push")
    def push():
        data = body()
        seconds = number(data.get("seconds", 15), 3, 120, "seconds")
        if data.get("file") is not None:  # "show it on the Matrix": try a media file on the real panel
            name, fit = data["file"], data.get("fit", "fit")
            if "media" not in modules:
                return jsonify(error="no media module installed"), 409
            if not isinstance(fit, str) or fit not in modules["media"].styles:   # (a list can't even be looked up)
                return jsonify(error=f"fit: one of {', '.join(modules['media'].styles)}"), 422
            if not isinstance(name, str) or media.resolve(name) is None or (name.startswith("built-in/") and media.screen_of(name) is None):
                return jsonify(error=f"no such media file: {name}"), 404
            speed = number(data.get("speed", 1), 0.1, 4, "speed")
            live.push(Entry("media", fit, seconds, {"file": name, "speed": speed}))
            logging.getLogger("bongo.web").info("showing %s on the panel for %s s", name, seconds)
            return jsonify(ok=True, live=live.status())
        text = str(data.get("text", "")).strip()[:200]
        if not text:
            return jsonify(error="nothing to show"), 400
        if "announcements" in modules:
            entry = Entry("announcements", "banner", seconds,
                          {"items": [{"title": str(data.get("title", ""))[:40], "text": text}]})
        elif "text" in modules:
            entry = Entry("text", "scroll", seconds, {"text": text})
        else:
            return jsonify(error="no text module installed"), 409
        live.push(entry)
        return jsonify(ok=True, live=live.status())

    # -- modules and config -------------------------------------------------------------------
    @app.get("/api/modules")
    def module_list():
        from bongo import abilities
        have = addons.installed()
        cards = {k for k, info in have.items() if abilities.has_card(info.get("abilities"))}   # (a card of its own in Settings)

        def own_page(m) -> dict:
            """Its own page on the dashboard (bongo/pages.py), for "Open <title>" on the Now page and in its screens' editor:
            only one that may be shown (agreed to at install, and not refused), so never a link that leads to a refusal."""
            info = have.get(m.id)
            page = ((info or {}).get("abilities") or {}).get("page") if addons.is_imported(m) and isinstance(info, dict) else None
            return {"page": {"title": page["title"], "path": f"/m/{m.id}"}} if page and not pages.refused(info) else {}
        return jsonify([{**describe(m), **({"imported": True} if addons.is_imported(m) else {}),
                         **({"settings_card": True} if m.id in cards and addons.is_imported(m) else {}), **own_page(m)}
                        for m in list(modules.values())])   # (a copy: an install may change it meanwhile)

    # -- a module's shared secrets (Module.secrets; bongo/private.py): saved apart from the config, one value for
    # all the module's screens. Never sent back: the module list says only whether one is saved -------------------
    def secret_module(module_id, name):
        module = modules.get(module_id)
        if module is None or name not in module.secrets:
            abort(404, "no such setting")
        return module

    def secret_changed(module, name, what):
        preview_style.cache_clear()   # previews are drawn with it (or without it) from now on
        logging.getLogger("bongo.web").info("%s: %s %s by %s", module.id, name, what,
                                            (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        return jsonify(ok=True, set=private.saved(module.id, name))

    @app.put("/api/modules/<module_id>/secrets/<name>")
    def secret_save(module_id, name):
        module = secret_module(module_id, name)
        try:
            private.keep(module.id, name, body().get("value"))
        except ValueError as error:
            return jsonify(error=str(error)), 422
        return secret_changed(module, name, "saved")

    @app.delete("/api/modules/<module_id>/secrets/<name>")
    def secret_forget(module_id, name):
        module = secret_module(module_id, name)
        private.forget(module.id, name)
        return secret_changed(module, name, "cleared")

    # -- imported modules (Settings > Modules > Import; bongo/addons.py) ------------------------------
    def builtin_ids():
        return [k for k, m in list(modules.items()) if not addons.is_imported(m)]

    def hardware_on():
        return cfg.hardware_enabled(load())   # Settings > Device > Hardware (off: modules asking for it still install)

    def hardware_given() -> list[dict]:
        """Every pin and address given to a module's hardware (bongo/abilities.py ``STORE.assignments``), with the
        device's label and a pin's header pin, for the Hardware box and the modules' rows. Only the pure rules."""
        from bongo import abilities
        from bongo.hardware import rules
        labels = {(k, f["name"][len(abilities.HW):]): f["label"] for k, info in addons.installed().items() if isinstance(info, dict)
                  for f in abilities.hardware_fields(info.get("abilities") or {})}
        return [{**a, "label": labels.get((a["module"], a["name"]), a["name"]),
                 **({"header": rules.HEADER_PINS.get(a["pin"])} if "pin" in a else {})} for a in abilities.STORE.assignments()]

    def addon_list():
        from bongo.sandbox import gate as gates, jail
        blocked = gates._gate.blocked if gates._gate else {}
        on = hardware_on()
        shown = [addons.public(k, info, blocked.get(k), on) for k, info in sorted(addons.installed().items())]
        if any("hardware" in m for m in shown):   # what each was given ("uses GPIO 25 and 0x62"; removing it frees them)
            given = hardware_given()
            for m in shown:
                if "hardware" in m:
                    m["hardware"]["given"] = [a for a in given if a["module"] == m["id"]]
        return {"modules": shown, "enforced": jail.can_shut_in()}

    # -- Settings > Device > Hardware (hardware-scoping.md, section 7): experimental, untested on real hardware ------
    @app.get("/api/hardware")
    def hardware_get():
        """What the Hardware box shows: the switch, the pins this panel's wiring leaves and who has each, whether I2C
        is on, what is given to modules, and how many modules ask for hardware. Off, nothing is looked at but the
        config and the pure rules (inert when off). While the hardware helper runs (step 7), its state ("helper"),
        whether the bus can be looked at ("can_scan") and the last look ("scan") come from it, and GPIO7-11 are
        offered when SPI is off. On, the shared sensors ("sensors", step 8) are the owner's own, with what the helper
        last read of each and the modules that read it; what is given to modules says how it is ("state")."""
        from bongo import abilities
        from bongo.hardware import rules
        config = load()
        on = cfg.hardware_enabled(config)
        panel = config.get("panel") if isinstance(config.get("panel"), dict) else {}
        gpio = rules.gpio_rules(panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel", 1),
                                abilities.spi_facts() if on else None)
        given = hardware_given()
        box = hardware_box() if on else {}
        for a in given:                       # (how each is now, while the helper runs: "answering", or why it isn't given)
            a.update((box.get("given") or {}).get(f"{a['module']}/{a['name']}") or {})
        by_pin = {a["pin"]: a for a in given if "pin" in a}
        asking = sum(1 for info in addons.installed().values()
                     if isinstance(info, dict) and abilities.asks_hardware(info.get("abilities")))
        return jsonify({
            "enabled": on, "experimental": abilities.EXPERIMENTAL, "asking": asking,
            "panel": {"mapping": panel.get("hardware_mapping"), "rows": panel.get("rows"), "parallel": panel.get("parallel", 1)},
            "gpio": {"available": gpio.available, "reason": gpio.reason, "spi": gpio.spi,
                     "pins": [{"gpio": p, "header": rules.HEADER_PINS.get(p), "given": by_pin.get(p)} for p in gpio.free]},
            # only looked at while it is on: the bus's device node, never opened
            "i2c": {"on": rules.i2c_bus_present(), "bus": 1, "khz": 100, "reserved": "0x68"} if on else None,
            "given": given, "helper": box.get("helper"), "can_scan": bool(box.get("can_scan")),
            "scan": hardware_scan_marked(box.get("scan")) if on else None, "sensors": hardware_sensors(box) if on else []})

    def hardware_sensors(box: dict) -> list[dict]:
        """The shared sensors for the box: each with its driver (marked unverified there), what the helper last read
        ("21.4 °C · 48 %"), whether that read worked, and the modules reading it."""
        from bongo import abilities
        from bongo.hardware import rules
        names = {k: str(info.get("name") or k) for k, info in addons.installed().items() if isinstance(info, dict)}
        routes = box.get("routes") or abilities.reading_routes()
        out = []
        for s in abilities.SENSORS.all():
            got = (box.get("sensors") or {}).get(s["id"]) or {}
            values = got.get("values") or {}
            kinds = rules.DRIVERS[s["driver"]]["kinds"]
            out.append({"id": s["id"], "name": s["name"], "driver": rules.DRIVERS[s["driver"]]["label"],
                        "address": s["address"], "kinds": list(kinds),
                        "reading": " · ".join(reading_text(k, values[k]) for k in kinds if k in values) or None,
                        "ok": got.get("ok"), **({"problem": got.get("refused") or wire_reason(got.get("reason"))}
                                                if got.get("ok") is False else {}),
                        "used_by": sorted({names.get(m, m) for m, route in routes.items() if s["id"] in route.values()})})
        return out

    def reading_text(kind: str, value) -> str:
        from bongo.hardware import rules
        return f"{value:.1f} {rules.UNITS[kind]}" if kind in ("temperature",) else f"{value:.0f} {rules.UNITS[kind]}"

    def wire_reason(reason) -> str | None:
        """A failed read's reason in words (the helper's fixed set)."""
        if not reason:
            return None
        from bongo.hardware import wire
        return wire.REASONS.get(reason, "hardware unavailable")

    def hardware_scan_marked(scan):
        """The last look, with the shared sensors as they are now (one set up or removed since the look)."""
        if not scan:
            return scan
        from bongo import abilities
        from bongo.hardware import rules
        shared = {s["address"]: s["name"] for s in abilities.SENSORS.all()}
        found = []
        for f in scan.get("found", []):
            f = dict(f)
            if f.get("address", "").lower() in shared:
                f = {"address": f["address"], "state": "sensor", "sensor": shared[f["address"].lower()]}
            elif f.get("state") == "sensor":
                f = {"address": f["address"], "state": "free"}
                if drivers := rules.drivers_at(f["address"]):
                    f["drivers"] = [{"id": d, "label": rules.DRIVERS[d]["label"]} for d in drivers]
            found.append(f)
        return {**scan, "found": found}

    def hardware_changed():
        """Tell the running helper (if it runs) to look at what is set up now, not at its next look."""
        import sys
        service = sys.modules.get("bongo.hardware.service")
        if service is not None:
            service.wake()

    @app.post("/api/hardware/sensors")
    def hardware_sensor_add():
        """"Set up as a sensor": a chip the look found at a known kind's address, read by the driver the owner picks
        and shared with every module that asks for its kinds. Only while Hardware is on. Answers with the whole box."""
        from bongo import abilities
        if not hardware_on():
            return jsonify(error="Switch Hardware on first."), 409
        data = body()
        with save_lock:
            try:
                abilities.SENSORS.add(data.get("address"), data.get("driver"), data.get("name"))
            except abilities.Problem as error:
                return jsonify(error=str(error)), 422
        hardware_changed()
        return hardware_get()

    @app.put("/api/hardware/sensors/<sensor_id>")
    def hardware_sensor_rename(sensor_id):
        from bongo import abilities
        if not hardware_on():
            return jsonify(error="Switch Hardware on first."), 409
        with save_lock:
            try:
                abilities.SENSORS.rename(sensor_id, body().get("name"))
            except KeyError:
                abort(404, "no such sensor")
            except abilities.Problem as error:
                return jsonify(error=str(error)), 422
        return hardware_get()

    @app.delete("/api/hardware/sensors/<sensor_id>")
    def hardware_sensor_remove(sensor_id):
        """A module that read it reads the first other sensor of its kind from now on, or nothing."""
        from bongo import abilities
        if not hardware_on():
            return jsonify(error="Switch Hardware on first."), 409
        with save_lock:
            try:
                abilities.SENSORS.remove(sensor_id)
            except KeyError:
                abort(404, "no such sensor")
        hardware_changed()
        return hardware_get()

    @app.post("/api/hardware/test-button")
    def hardware_test_button():
        """"Test the button": the next press of a module's button within 20 seconds is caught here, not passed to the
        module. Then GET it to see whether it came ("waiting", "pressed" or "over")."""
        import sys
        data = body()
        service = sys.modules.get("bongo.hardware.service")
        module_id, name = data.get("module"), data.get("name")
        if not isinstance(module_id, str) or not isinstance(name, str):
            return jsonify(error="send the module and the button's name"), 422
        if not hardware_on() or service is None:
            return jsonify(error="Hardware isn't running, so the button can't be tested now."), 409
        if why := service.test_button(module_id, name):
            return jsonify(error=f"It can't be tested now: {why}."), 409
        return jsonify(state="waiting", seconds=service.TEST_FOR)

    @app.get("/api/hardware/test-button")
    def hardware_test_state():
        import sys
        service = sys.modules.get("bongo.hardware.service")
        state = service.test_state(request.args.get("module", ""), request.args.get("name", "")) if service else None
        return jsonify(state=state or "over")

    def hardware_box() -> dict:
        """The running helper's part of the box (bongo/hardware/service.py), or nothing while it isn't running. Never
        imports it: it is loaded only by the display, once the panel is up and Hardware is on."""
        import sys
        service = sys.modules.get("bongo.hardware.service")
        try:
            return service.status() if service is not None else {}
        except Exception:   # noqa: BLE001 - the box still shows the rest
            logging.getLogger("bongo.hardware").warning("couldn't read the hardware helper's state", exc_info=True)
            return {}

    @app.post("/api/hardware/scan")
    def hardware_scan():
        """"Look for I2C devices": only when asked, only while Hardware is on and its helper runs. Answers with the
        whole box, as GET /api/hardware does, with the look's result in "scan"."""
        import sys
        service = sys.modules.get("bongo.hardware.service")
        if not hardware_on() or service is None or not hardware_box().get("can_scan"):
            return jsonify(error="The hardware helper isn't running, so the bus can't be looked at now."), 409
        found = service.scan()
        if "error" in found:
            return jsonify(error=f"Couldn't look: {found['error']}."), 409
        return hardware_get()

    @app.get("/api/addons")
    def addons_get():
        return jsonify(addon_list())

    def one_at_a_time():
        if addons.busy():
            abort(409, "Another module is being checked; wait for it to finish.")

    def is_github(url):
        import urllib.parse
        return bool(addons.GITHUB.match(url)) or (urllib.parse.urlsplit(url).hostname or "").lower() in ("github.com", "www.github.com")

    @app.post("/api/addons/source")
    def addons_source():
        """What a link is, before it's fetched: GitHub (as always), or another place with the warnings that are true
        of it (bongo/linkfetch.py). Nothing is fetched yet."""
        from bongo import linkfetch
        url = str(body().get("url", "")).strip()[:500]
        try:
            if is_github(url):
                addons.parse_github(url)
                return jsonify(kind="github", warnings=[])
            return jsonify(linkfetch.describe(url))
        except addons.ImportProblem as error:
            return jsonify(error=str(error)), 422

    @app.post("/api/addons/check")
    def addons_check():
        """Fetch a module from a link, check it and try it on a test screen (the page polls the job). A link that
        isn't GitHub needs the owner to have ticked its warnings (accept_source), and may bring a project's access
        token, kept only in the job until a module from it is installed."""
        from bongo import linkfetch, standins
        data = body()
        url = str(data.get("url", "")).strip()[:500]
        one_at_a_time()
        secret = None
        try:
            if is_github(url):
                addons.parse_github(url)
            else:
                linkfetch.parse(url)
                if data.get("accept_source") is not True:
                    return jsonify(error="Tick that you understand the warning first."), 422
                if data.get("access_token"):
                    try:
                        secret = linkfetch.clean_token(data["access_token"])
                    except ValueError as error:
                        return jsonify(error=str(error)), 422
                    standins.hush([secret])   # (never in a log line from here on)
        except addons.ImportProblem as error:
            return jsonify(error=str(error)), 422
        return jsonify(addons.start(url, url=url, builtin_ids=builtin_ids(), secret=secret).public()), 202

    @app.post("/api/addons/check/<token>/choose")
    def addons_choose(token):
        """The modules picked from a repository of several: each is checked and tried in turn."""
        try:
            jobs = addons.choose(token, body().get("folders"), builtin_ids())
        except addons.Busy as error:
            return jsonify(error=str(error)), 409
        except addons.ImportProblem as error:
            return jsonify(error=str(error)), 422
        return jsonify(jobs=[j.public() for j in jobs]), 202

    @app.post("/api/addons/upload")
    def addons_upload():
        """The same for a .zip someone sent."""
        request.max_content_length = addons.MOST_DOWNLOAD + 64 * 1024
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            abort(400, "choose the module's .zip file")
        one_at_a_time()
        fd, tmp = tempfile.mkstemp(suffix=".zip", dir=addons.staging())
        try:
            with os.fdopen(fd, "wb") as f:
                shutil.copyfileobj(upload.stream, f)
            job = addons.start(upload.filename, upload=Path(tmp), upload_name=upload.filename, builtin_ids=builtin_ids())
        except BaseException:   # (a full card part-way: the half-written .zip must not stay in the staging folder)
            Path(tmp).unlink(missing_ok=True)
            raise
        return jsonify(job.public()), 202

    @app.post("/api/addons/<module_id>/update")
    def addons_update(module_id):
        """Fetch a newer version of an imported module and try it; installing it is the same as at first."""
        info = addons.installed().get(module_id)
        if info is None:
            abort(404, "no such module")
        url = addons.update_link(info)
        if url is None:
            return jsonify(error="It wasn't installed from a release, tag or branch: import the new version again."), 422
        from bongo import linkfetch, standins
        src = info.get("source") or {}
        secret = linkfetch.token_for(src)
        sent = body().get("access_token")
        if sent and src.get("kind") == "gitlab":   # a new token (the kept one was refused): kept once this update installs
            try:
                secret = linkfetch.clean_token(sent)
            except ValueError as error:
                return jsonify(error=str(error)), 422
            standins.hush([secret])
        one_at_a_time()
        return jsonify(addons.start(url, url=url, builtin_ids=builtin_ids(), update_of=module_id,
                                    folder=src.get("folder"), secret=secret).public()), 202

    @app.get("/api/addons/check/<token>")
    def addons_job(token):
        job = addons.JOBS.get(token)
        if job is None:
            abort(404, "that import has expired; start it again")
        return jsonify(job.public(hardware_on=hardware_on()))

    @app.delete("/api/addons/check/<token>")
    def addons_cancel(token):
        job = addons.JOBS.get(token)
        if job is None:   # only a job's own token ever names a folder to tidy away
            abort(404, "that import has expired; start it again")
        if job.state in ("installing", "installed"):   # leaving the page mid-install: it carries on
            return jsonify(error="That module is being installed, or already has been."), 409
        addons.drop(token)
        return jsonify(ok=True)

    @app.post("/api/addons/install")
    def addons_install():
        data = body()
        job = addons.JOBS.get(str(data.get("token", "")))
        if data.get("trust") is not True:
            return jsonify(error="Tick that you trust its author first."), 422
        if job is not None and job.state in ("installing", "installed"):   # Install pressed twice
            return jsonify(error="That module has already been installed."), 409
        if job is None or job.state != "ready":
            return jsonify(error="That import has expired; start it again."), 404
        if (job.manifest or {}).get("author") != data.get("author"):
            return jsonify(error="Tick that you trust its author first."), 422
        # what it asks for beyond its screens must have been on the page that sent this: a page left open from
        # before an update of the Matrix wouldn't have listed it, and nothing is agreed to unseen
        asked = sorted(w["key"] for w in job.public().get("abilities", []))
        if asked and sorted(map(str, data.get("abilities") or [])) != asked:
            return jsonify(error="This module asks for more than this page showed. Reload the page and look at it again."), 422
        from bongo import abilities
        raw = abilities.raw_asked(job.manifest.get("abilities"))
        if raw and data.get("raw_access") is not True:   # the second tick (hardware-scoping.md, section 6)
            return jsonify(error=abilities.raw_refusal(job.manifest.get("abilities"))), 422
        if (tick := job.page_tick()) and data.get("page_access") is not True:   # its page's second tick
            return jsonify(error=f"Tick “{tick.split('. ')[0]}” first."), 422
        updating = job.manifest["id"] in modules
        who = (pairing.check(request.cookies.get(COOKIE)) or {}).get("name")
        try:
            info = addons.install(job.token, modules, raw_access=bool(raw) and data.get("raw_access") is True, by=who,
                                  page_access=data.get("page_access") is True)
        except addons.ImportProblem as error:
            return jsonify(error=str(error)), 409
        finally:
            background.sync(load())   # its background task, if it has one and is switched on (the new version's, after an update)
        hardware_changed()   # (what it asks for, and keeps from before an update: the helper looks now)
        preview_style.cache_clear()
        if updating:   # a new version: the panel reloads its screens, so a setting the new one no longer has is
            live.apply_config()   # tidied away (config.tidy) now, rather than that screen being skipped until a restart
        logging.getLogger("bongo.addons").info("module %s installed by %s%s", job.manifest["id"], who,
                                               f" (direct access to {', '.join(raw)} agreed to)" if raw else "")
        return jsonify({**addon_list(), "installed": job.manifest["id"], "name": info["name"]})

    @app.patch("/api/addons/<module_id>")
    def addons_change(module_id):
        data = body()
        if not isinstance(data.get("only_listed"), bool):
            return jsonify(error="send only_listed: true or false"), 422
        try:
            addons.set_only_listed(module_id, data["only_listed"], modules)
        except KeyError:
            abort(404, "no such module")
        preview_style.cache_clear()
        return jsonify(addon_list())

    # -- a module's own page (bongo/pages.py): /m/<id> on the dashboard, in a sealed frame, for paired browsers --------
    def page_of(module_id: str) -> tuple[dict, dict]:
        """(what is installed of it, its "page" ability) for an imported module with a page; 404 otherwise."""
        info = addons.installed().get(module_id) if addons.ID.fullmatch(module_id or "") else None
        page = ((info or {}).get("abilities") or {}).get("page") if isinstance(info, dict) else None
        if not page:
            abort(404, "That module has no page")
        if pages.refused(info):        # (a module with a page may keep no secrets, nor reach the home network or hardware)
            abort(409, "Its page is refused: " + pages.refused(info))
        return info, page

    def page_running(module_id: str) -> bool:
        return module_id in modules and module_id not in cfg.modules_off(load())

    @app.get("/api/pages/<module_id>")
    def module_page(module_id):
        info, page = page_of(module_id)
        return jsonify(id=module_id, name=info.get("name") or module_id, title=page["title"], on=page_running(module_id))

    @app.get("/api/pages/<module_id>/frame")
    def module_page_frame(module_id):
        """The page's own file, for the dashboard's frame only: sandboxed by its headers (pages.CSP) whoever opens it."""
        try:
            _, page = page_of(module_id)
            base = (addons.folder() / module_id).resolve()
            path = base / page["file"]
            try:
                if path.is_symlink() or not path.resolve().is_relative_to(base) or not path.is_file():
                    abort(404, "Its page's file is missing: import the module again")
                data = path.read_bytes()[:pages.MOST_FILE + 1]
            except OSError:
                abort(404, "Its page's file couldn't be read")
            if len(data) > pages.MOST_FILE:
                abort(404, "Its page's file is too big")
            response = Response(data, content_type="text/html; charset=utf-8")
        except HTTPException as error:   # (refused or missing: the answer is sandboxed all the same)
            response = jsonify(error=error.description)
            response.status_code = error.code
        response.headers.update(pages.HEADERS)
        return response

    def page_stream(first: list, opening=None, token=None):
        """A page's connection (text/event-stream): ``first``, then what its module sends, until it closes.
        ``opening`` opens the page (pages.Hub.open) once the stream is first read, not before: a request whose body
        is never read (a HEAD, a client gone at once) leaves no page open, since only the stream closes it."""
        def stream():
            page = None
            try:
                yield "retry: 3000\n\n"
                if opening is not None:
                    try:
                        page = opening()
                    except pages.Full as error:
                        first[-1:] = [{"type": "full", "text": str(error)}]   # (instead of its hello)
                    else:
                        first.append({**first.pop(), "page": page.token, "me": page.sender})
                for item in first:
                    yield f"data: {json.dumps(item, separators=(',', ':'))}\n\n"
                while page is not None:
                    got = pages.HUB.wait(page, pages.HEARTBEAT)
                    if got is None:
                        break
                    # still paired? Before anything is sent, and each quiet spell: unpaired meanwhile (by any route,
                    # even the file edited by hand), the page goes, hearing nothing more
                    if got != [{"type": "replaced"}] and pairing.check(token) is None:
                        break
                    if not got:
                        yield ": still here\n\n"
                        continue
                    for item in got:
                        yield f"data: {json.dumps(item, separators=(',', ':'))}\n\n"
                    if got[-1].get("type") in ("off", "replaced"):
                        break
            finally:
                if page is not None:
                    pages.HUB.close(page)
        response = Response(stream(), mimetype="text/event-stream")
        response.headers.update({"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        return response

    @app.get("/api/pages/<module_id>/events")
    def module_page_events(module_id):
        """One open page: its module hears it open (``Background.page_opened``) and close when this connection ends."""
        if request.method != "GET":    # (Flask answers HEAD for a GET route: a HEAD reads no stream, so no page)
            return jsonify(error="GET only"), 405
        info, page = page_of(module_id)
        token = request.cookies.get(COOKIE)
        device = pairing.check(token)
        if device is None:
            return jsonify(error="not paired"), 401
        if not page_running(module_id):
            return page_stream([{"type": "off"}])
        return page_stream([{"type": "hello", "title": page["title"]}], lambda: pages.HUB.open(module_id, device), token)

    @app.post("/api/pages/<module_id>/close")
    def module_page_close(module_id):
        """The dashboard says one of this browser's pages has gone (sent with keepalive as the tab goes)."""
        page_of(module_id)
        device = pairing.check(request.cookies.get(COOKIE)) or {}
        return jsonify(ok=pages.HUB.close_token(body().get("page"), module_id, str(device.get("id"))))

    @app.post("/api/pages/<module_id>/send")
    def module_page_send(module_id):
        """A message from an open page to its module (bongo/pages.py has the limits). Too big or too fast: dropped,
        and the answer says so, but it is never an error."""
        page_of(module_id)
        if request.content_length is None:   # (a chunked body: its size isn't known before it is read)
            return jsonify(error="Send it with a Content-Length."), 411
        if request.content_length > pages.MOST_IN + 512:
            return jsonify(ok=True, dropped="size"), 202
        request.max_content_length = pages.MOST_IN + 512
        data = body()
        device = pairing.check(request.cookies.get(COOKIE)) or {}
        page = pages.HUB.find(data.get("page"), module_id, str(device.get("id")))
        if page is None or "data" not in data:
            return jsonify(error="That page has closed: open it again."), 410
        said = pages.HUB.message(page, data["data"])
        if said == "gone":
            return jsonify(error="That page has closed: open it again."), 410
        return jsonify(ok=True, **({} if said == "ok" else {"dropped": said})), 202

    # -- an imported module's own settings (bongo/abilities.py): a card of its own in Settings ----------------
    def hardware_headers(card: dict) -> dict:
        """A pin field also says each pin's header pin ("GPIO 19 · header pin 35"), for whoever wires it."""
        if any(f.get("type") == "gpio" for f in card["fields"]):
            from bongo.hardware import rules
            for f in card["fields"]:
                if f.get("type") == "gpio":
                    f["headers"] = {p: rules.HEADER_PINS.get(p) for p in rules.HEADER_PINS}
        return card

    def sensor_now(card: dict, module_id: str) -> dict:
        """A reading field also says what its sensor read last ("Now 21.4 °C"), while the hardware helper runs."""
        import sys
        service = sys.modules.get("bongo.hardware.service")
        kinds = [f["kind"] for f in card["fields"] if f.get("type") == "sensor"]
        if service is not None and kinds:
            got = service.readings_for(module_id, kinds)
            for f in card["fields"]:
                if f.get("type") == "sensor" and (got.get(f["kind"]) or {}).get("ok"):
                    f["now"] = reading_text(f["kind"], got[f["kind"]]["value"])
        return card

    def hardware_trouble(module_id: str) -> dict:
        """While the hardware helper runs: whether the module's direct access is paused for 30 minutes ("paused"),
        which of its inputs are ignored for firing too often ("noisy": their names) and which of its I2C devices are
        waiting their turn on the shared bus ("sharing": their names; "sharing_text": the box's words for each, which
        say whether it used its own tenth or the bus is shared), from what the box shows."""
        import sys
        if "bongo.hardware.service" not in sys.modules:
            return {}
        given = hardware_box().get("given") or {}
        mine = {k.split("/", 1)[1]: v for k, v in given.items() if k.split("/", 1)[0] == module_id and isinstance(v, dict)}
        return {"states": {n: v.get("state") for n, v in mine.items()},   # ("ok": its button can be tested)
                "paused": any(v.get("trouble") == "paused" for v in mine.values()),
                "noisy": sorted(n for n, v in mine.items() if v.get("trouble") == "noisy"),
                "sharing": sorted(n for n, v in mine.items() if v.get("trouble") == "sharing"),
                "sharing_text": {n: v.get("state_text", "") for n, v in mine.items() if v.get("trouble") == "sharing"}}

    def module_card(module_id):
        from bongo import abilities
        from bongo.sandbox import gate as gates
        info = addons.installed().get(module_id)
        if info is None or not abilities.has_card(info.get("abilities")):
            abort(404, "that module has no settings of its own")
        asked = info["abilities"]
        home = gates._gate.home_said(module_id) if gates._gate and asked.get("home_address") else None
        config = load()
        return {"id": module_id, "name": info.get("name"), "description": info.get("description") or "",
                "on": module_id not in cfg.modules_off(config), "background": bool(asked.get("background")),
                **sensor_now(hardware_headers(abilities.STORE.public(module_id, asked, config.get("panel"))), module_id),   # (a secret is only ever "set" or not)
                # "Hardware is off on this Matrix" while it is (its pins and addresses can still be given)
                **({"hardware": {**abilities.review(asked, cfg.hardware_enabled(config)), "asked": asked["hardware"],
                                 **hardware_trouble(module_id)}}
                   if abilities.asks_hardware(asked) else {}),
                "status": abilities.STORE.status(module_id) if asked.get("background") else None,
                # the address it last connected to, or why the gate didn't let it through
                "home": home, "only_listed": info.get("only_listed", True)}

    @app.get("/api/addons/<module_id>/settings")
    def addons_settings(module_id):
        return jsonify(module_card(module_id))

    @app.put("/api/addons/<module_id>/settings")
    def addons_settings_save(module_id):
        from bongo import abilities
        sent = body().get("values")
        with save_lock:
            info = addons.installed().get(module_id)
            if info is None or not abilities.has_card(info.get("abilities")):
                abort(404, "that module has no settings of its own")
            try:
                changed = abilities.STORE.change(module_id, info["abilities"], sent, load().get("panel"))
            except abilities.Problem as error:
                return jsonify(error=str(error)), 422
            addons.apply_home(module_id, info)   # the gate goes by the address as it is now (none: nothing allowed)
        hardware_changed()   # (a pin or an address given or cleared: the helper looks now, not in 5 seconds)
        preview_style.cache_clear()
        # (never what was typed, nor which secret: only the names of the other fields that changed)
        from bongo.sandbox.modlog import logger
        what = ", ".join(changed["names"])[:200] + (" and " if changed["names"] and changed["secrets"] else "") + (
            f"{changed['secrets']} secret{'' if changed['secrets'] == 1 else 's'}" if changed["secrets"] else "")
        logger(module_id).info("module %s: its settings were saved by %s (%s)", module_id,
                               (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"), f"changed: {what}" if what else "nothing changed")
        return jsonify(module_card(module_id))

    @app.delete("/api/addons/<module_id>")
    def addons_remove(module_id):
        """Remove an imported module, and its screens from the playlist and overlays."""
        if module_id not in addons.installed():
            abort(404, "no such module")
        with save_lock:   # (a save landing between reading the config and writing it back would be lost)
            config = load()
            playlist = [e for e in config.get("playlist", []) if not (isinstance(e, dict) and e.get("module") == module_id)]
            overlays = [e for e in config.get("overlays", []) if not (isinstance(e, dict) and e.get("module") == module_id)]
            off = [m for m in config.get("modules_off", []) if m != module_id]
            try:
                addons.remove(module_id, modules)
            except KeyError:   # removed by another press a moment ago
                abort(404, "no such module")
            preview_style.cache_clear()
            background.sync(config)
            hardware_changed()   # (what it had is free again: the helper lets it go now)
            changed = {"playlist": playlist, "modules_off": off, **({"overlays": overlays} if "overlays" in config else {})}
            save = any(config.get(k) != v for k, v in changed.items())
            if save:
                cfg.save({**config, **changed}, config_path)
        if save:
            live.apply_config()
        return jsonify({**addon_list(), "screens_removed": len(config.get("playlist", [])) - len(playlist)})

    @app.get("/api/config")
    def get_config():
        return jsonify(standins.mask(load(), modules))   # (a secret saved with a screen is never sent back: its stand-in is)

    def revisions(config) -> dict:
        """A short mark for each section of the config as it is saved now. A page keeps the marks it
        loaded and sends them back with a save, so a save made from an old copy can be told apart."""
        return {key: hashlib.sha1(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]
                for key, value in config.items()}

    @app.get("/api/config/revisions")
    def get_revisions():
        return jsonify(revisions(load()))

    @app.put("/api/config")
    def put_config():
        sent = body()
        for _ in range(5):   # (only again when another save landed while this one was being checked)
            answer = save_config(dict(sent))
            if answer is not None:
                return answer
        # not 409: that tells the page another phone changed this section, and it offers to replace theirs
        return jsonify(error="The Matrix was busy saving; try again.", busy=True), 503

    def save_config(data):
        current = load()
        # "_base": the marks of the sections this page loaded. A section that has changed since (another
        # phone or tab saved it) isn't silently replaced: the page is told, and asks its user. A save
        # without "_base" (the page chose to overwrite; an older page; a script) goes through as before.
        base = data.pop("_base", None)
        if base is not None:
            if not isinstance(base, dict):
                return jsonify(problems=["_base: send an object"]), 422
            now = revisions(current)

            def same(key):   # the section already holds what this page sends: saving it replaces nothing of anyone's
                if key == "panel" and isinstance(data[key], dict) and isinstance(current.get(key), dict):
                    return cfg.merge_panel(current[key], data[key]) == current[key]
                if key in ("safe_area", "web") and isinstance(data[key], dict) and isinstance(current.get(key), dict):
                    return {**current[key], **data[key]} == current[key]
                return data[key] == current.get(key)
            changed = sorted(key for key in data if key in base and base[key] != now.get(key, "-") and not same(key))
            if changed:
                return jsonify(error="Changed on another device since this page loaded: " + ", ".join(changed),
                               conflict=changed, revisions=now), 409
        for key in ("panel", "safe_area", "web"):   # merged key by key below: never replaced by null or a list
            if key in data and not isinstance(data[key], dict):
                return jsonify(problems=[f"{key}: send an object"]), 422
        data = standins.unmask(data, current, modules)   # (the stand-in a page holds for a saved secret: the secret again)
        data = font_tools.renamed(data)                   # (a removed font named by a page loaded before the update)
        for side, value in (data.get("safe_area") or {}).items():   # 1e999 would overflow turning it into pixels
            if isinstance(value, float) and not math.isfinite(value):
                return jsonify(problems=[f"safe_area: {side} must be a number of pixels"]), 422
        if "web" in data:   # only the hub picture and the badge colour can change here; the address stays in data/config.json
            web, now = data["web"], current["web"]
            if any(k not in ("hub_picture", "badge") and (k not in now or v != now[k] or type(v) is not type(now[k]))
                   for k, v in web.items()):
                return jsonify(problems=["web: change the dashboard's address in data/config.json on the Pi"]), 422
            if not isinstance(web.get("hub_picture", True), bool):
                return jsonify(problems=["web: hub_picture must be true or false"]), 422
            if web.get("badge") is not None and web["badge"] not in logo.COLOURS:
                return jsonify(problems=[f"web: badge is one of {', '.join(logo.COLOURS)}, or null for automatic"]), 422
            data = {**data, "web": {k: v for k, v in web.items() if k in ("hub_picture", "badge")}}
        merged = {**current, **data}
        for key in ("panel", "safe_area", "web"):  # these merge key by key, so a page can send just one
            if isinstance(data.get(key), dict):
                merged[key] = {**current[key], **data[key]}
        if isinstance(data.get("panel"), dict):   # (a null for a PWM setting clears it: config.merge_panel)
            merged["panel"] = cfg.merge_panel(current["panel"], data["panel"])
        # only problems this save brings in block it: something already wrong elsewhere in the
        # saved config (fix it on its own page) mustn't stop you saving, say, the safe area
        before = set(cfg.validate(current, modules))
        problems = [p for p in cfg.validate(merged, modules) if p not in before]
        if problems:
            return jsonify(problems=problems), 422
        if merged == current:
            return jsonify(ok=True, restart_needed=restart_needed(current), unchanged=True, revisions=revisions(current))
        problems = verify_new(current, merged, modules)
        if problems:
            return jsonify(problems=problems), 422
        # checked without the lock (a feed may take seconds to verify); saved under it only if nobody else
        # saved in between. If someone did, it's all checked again against theirs, so neither change is lost
        with save_lock:
            if load() != current:
                return None
            problems = panel_clash_problems(current, merged)   # (under the lock: just before it is saved)
            if problems:
                return jsonify(problems=problems), 422
            cfg.save(merged, config_path)
            marks = revisions(load())   # (under the lock: a save landing next can't put its marks in this answer)
        logging.getLogger("bongo.config").info("config saved by %s",
                                               (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        live.apply_config()
        background.sync(merged)   # a module switched on or off: its background task starts or stops with it
        for module_id in set(merged.get("modules_off") or []) - set(current.get("modules_off") or []):
            if addons.is_imported(modules.get(module_id)):   # switched off: an imported module stops running at all
                from bongo.sandbox import remote
                remote.stop(module_id)
        return jsonify(ok=True, restart_needed=restart_needed(merged), revisions=marks)

    # -- back up and restore (bongo/backup.py; Settings > Back up and restore) --------------------------
    @app.get("/api/backup")
    def backup_download():
        """The backup, as a file the browser saves. Never anything secret in it: see bongo/backup.py."""
        from bongo import backup
        config = load()
        made = backup.make(config, modules)
        data = backup.dump(made)
        name = backup.file_name(config.get("name") or netname.DEFAULT_NAME, dt.datetime.fromisoformat(made["made"]).date())
        if request.method == "GET":   # (not a HEAD: nothing was downloaded)
            backup.remember(config_path, name, len(data), dt.datetime.fromisoformat(made["made"]))
            logging.getLogger("bongo.backup").info("backup downloaded by %s",
                                                   (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        answer = Response(data, mimetype="application/json")
        answer.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        answer.headers["Cache-Control"] = "no-store"
        return answer

    @app.get("/api/backup/status")
    def backup_status():
        from bongo import backup
        # check_addresses: a backup made now would hold a web address, which may have a key in its path (the card says to look)
        return jsonify(last=backup.last(config_path), most=backup.MOST_BYTES,
                       check_addresses=backup.addresses(backup.make(load(), modules)))

    def backup_plan(current):
        """The plan for the backup file sent (its text), or the answer that says why not (nothing changed)."""
        from bongo import backup
        request.max_content_length = 8 * backup.MOST_BYTES   # room for the file as text inside JSON; ``read`` has the real limit
        try:
            if (request.content_length or 0) > 7 * backup.MOST_BYTES:   # (text in JSON can be six times its size: \u0000)
                backup.read("x" * (backup.MOST_BYTES + 1))           # refused in the same words as any file too big
            return backup.plan(backup.read(body().get("text")), current, modules), None
        except backup.Refused as error:
            return None, (jsonify(error=str(error), newer=error.newer, problems=error.problems, backup=error.about), 422)

    def backup_onto(plan):
        from bongo import backup
        # the file as saved (a damaged one: the copy from before the last save, as config.load reads it)
        return backup.onto(cfg._read(config_path) or cfg._read(cfg.backup_path(config_path)) or {}, plan)

    @app.post("/api/backup/review")
    def backup_review():
        """Step one of a restore: what the chosen file would replace and what to know first. Changes nothing."""
        plan, refused = backup_plan(load())
        return refused or jsonify(plan.review)

    @app.post("/api/backup/restore")
    def backup_restore():
        """Step two: all of it or none. The whole new config is checked before anything is written, and
        written in one go (config.save); the panel then picks it up as it does a dashboard save."""
        with save_lock:   # (no save can land between reading this Matrix's own settings and writing them back)
            plan, refused = backup_plan(load())
            if refused:
                return refused
            cfg.save(backup_onto(plan), config_path)   # only what a backup replaces: the rest of the file as it was
            marks = revisions(load())
        who = (pairing.check(request.cookies.get(COOKIE)) or {}).get("name")
        logging.getLogger("bongo.backup").info("backup of %s restored by %s: %d screens", plan.review["name"] or "a Matrix",
                                               who, plan.review["screens"])
        for note in plan.notes:
            logging.getLogger("bongo.backup").info("restore: %s", note)
        live.apply_config()
        # the marks change, so a page left open elsewhere is asked before its old copy replaces any of this
        return jsonify(ok=True, restart_needed=restart_needed(plan.config), revisions=marks, **plan.review)

    @lru_cache(maxsize=12)
    def preview_style(module, style, settings_json, width, height, pet, home_json="null", zone=None, calendar_json="null",
                      calendars_seen=None):   # calendars_seen: when the linked calendars last changed, so a new copy is drawn
        return modules[module].create(style or None, json.loads(settings_json),
                                      Context(width=width, height=height, fonts=fonts or Context().fonts, pet=pet,
                                              home=json.loads(home_json),    # the Matrix's location, as on the panel
                                              calendar=json.loads(calendar_json),   # ...its calendar colours
                                              tz=ZoneInfo(zone) if zone else None,    # ...and its time zone, not the Pi's
                                              preview=True))

    def calendars_changed():
        """When the linked calendars (their settings, or what was last read from them) last changed."""
        from bongo import calendars
        return tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in (calendars.FILE, calendars.CACHE))

    @app.get("/api/preview.png")
    def preview():
        """One frame of any module/style/settings, drawn by the real module code, placed in the
        configured safe area. ``t`` (epoch seconds) picks the moment, so the page can animate."""
        name = request.args.get("module", "")
        if name not in modules:
            return jsonify(error="unknown module"), 404
        if addons.is_imported(modules[name]) and name in cfg.modules_off(load()):
            return jsonify(error="that module is switched off"), 409   # off means its code doesn't run at all
        asked = request.args.get("style") or None
        if isinstance(asked, str) and getattr(modules[name].styles.get(asked), "popup_only", False) is True:
            return jsonify(error="that look is only ever a pop-up"), 404   # (Style.popup_only: its module shows it itself)
        try:
            settings = font_tools.renamed(json.loads(request.args.get("settings", "{}")))
            config = load()
            pet = pets.of(config)
            if "pet" in request.args:   # the pet as picked on the Pet page, not saved yet (the same checks as a save)
                rule = json.loads(request.args["pet"])
                if pets.problems(rule) or not isinstance(rule, dict):
                    return jsonify(error="; ".join(pets.problems(rule)) or "pet: must be an object"), 422
                pet = pets.of({"pet": rule})
            if isinstance(settings, dict) and standins.own_names(modules[name], request.args.get("style") or None):
                # a secret saved with a screen reaches the page as a stand-in (bongo/standins.py): drawn with the secret
                screen = {"module": name, "style": request.args.get("style") or None, "settings": settings}
                settings = standins.unmask({"playlist": [screen]}, config, modules)["playlist"][0]["settings"]
                gone = standins.stand_ins(modules[name], screen["style"], settings)
                settings = {k: v for k, v in settings.items() if k not in gone}   # (one that is gone: as if not set)
            settings_json = json.dumps(settings, sort_keys=True)
            area = cfg.safe_area(config)
            style = preview_style(name, request.args.get("style", ""), settings_json, area.width, area.height,
                                  pet, json.dumps(config.get("location"), sort_keys=True),
                                  config.get("timezone") or None, json.dumps(cfg.calendar_look(config), sort_keys=True),
                                  calendars_changed())
        except RecursionError:   # brackets nested thousands deep
            return jsonify(error="settings or pet: nested too deeply"), 422
        except (ValueError, TypeError, KeyError, OSError) as error:
            return jsonify(error=str(error)), 422
        t = number(request.args.get("t", time.time()), 0, 4_102_444_800, "t")  # up to 2100
        tz = style.ctx.now().tzinfo
        with render_lock:
            img = style.render(dt.datetime.fromtimestamp(t, tz))
            if popups.is_private(style):       # (Style.private: on the panel only, a padlock here)
                img = popups.stand_in(img.size)
            img = area.place(img)
        out = io.BytesIO()
        img.save(out, "PNG")
        return send_file(io.BytesIO(out.getvalue()), mimetype="image/png", max_age=0)

    # -- Preview on the panel: the editor's unsaved draft on the real panel for a while (bongo/web/panel_preview.py) --
    from bongo.web import panel_preview
    panel_preview.register(app, modules=modules, live=live, pairing=pairing, load=load, cookie=COOKIE, fonts=fonts)

    # -- the Pet module's Decor card: what each pet's home can have, its preview, Show on the Matrix (pet_decor.py) --
    from bongo.web import pet_decor
    pet_decor.register(app, modules=modules, live=live, pairing=pairing, load=load, cookie=COOKIE, fonts=fonts)

    # -- the Pet module's Playdates card, and the household's Matrixes asking each other (pet_playdates.py) --
    from bongo.web import pet_playdates
    pet_playdates.register(app, service=playdates, pairing=pairing, cookie=COOKIE)

    # -- playlists by time of day: what's on now, and "Play Evening now" (bongo/web/schedules.py) --
    from bongo.web import schedules
    schedules.register(app, live=live, load=load, config_path=config_path, save_lock=save_lock)

    @app.get("/api/places")
    def place_search():
        """Real places matching what's typed, for location settings (name -> coordinates)."""
        from bongo.modules.weather import data as weather
        query = request.args.get("q", "")
        try:
            return jsonify(places=places.search(query))
        except places.NoKey as error:   # the dashboard offers latitude and longitude by hand instead
            return jsonify(error=str(error), needs_key=True), 409
        except weather.Refused:
            return jsonify(error="Your OpenWeather API key isn't working yet, so places can't be searched. "
                                 "Type the latitude and longitude instead.", needs_key=True), 409
        except (OSError, ValueError) as error:
            logging.getLogger("bongo.web").warning("place search failed: %s", weather.hide(error))
            return jsonify(error="Couldn't search for places just now; check the Matrix's internet connection."), 502

    @app.get("/api/daylight")
    def daylight_curve():
        """Today's brightness through the day, for the graph in Settings > Device (Follow daylight): as saved,
        or as the card's sliders stand (?day=&dark=&gradual=). Worked out by the code the player uses
        (Schedule.level), so the graph can't say anything the panel doesn't do."""
        from bongo import daylight
        from bongo.schedule import Schedule
        config = load()
        draft, panel = {**daylight.settings(config), "follow": True}, dict(config["panel"])
        for name, key, low, into in (("day", "brightness", 1, panel), ("dark", "after_dark", 1, draft), ("gradual", "gradual", 0, draft)):
            if name in request.args:
                into[key] = int(number(request.args[name], low, 100, name))
        out = {"place": None, "sleep_level": None}
        try:
            home = config.get("location")
            schedule = Schedule.from_config({**config, "panel": panel, "daylight": draft})
            light = schedule.daylight
            out = {"place": home["name"] if daylight.located(home) and isinstance(home.get("name"), str) else None,
                   "sleep_level": schedule.sleep_brightness if schedule.sleeps and schedule.sleep_from else None}
            if light is None:   # no location: nothing to follow, and the panel keeps the plain daytime brightness
                return jsonify(**out, needs_location=True)
            drawn = daylight.curve(schedule, cfg.context_factory(config)().now())
            if not all(math.isfinite(level) for level in [drawn["now"]["level"], *(v for _, v in drawn["points"])]):
                raise ArithmeticError("the brightness came out as something that isn't a number")
        except Exception:
            # the player carries on at the daytime brightness when the sun can't be worked out (Schedule.level);
            # the card is told as plainly, never with an error page. One line in the log, with the reason.
            daylight.failed("drawing today's brightness")
            return jsonify(**out, trouble="Couldn't work out today's daylight. The panel keeps going; see Logs for why.")
        return jsonify(**out, day=round(light.day), dark=round(light.dark), gradual=round(light.gradual), word=daylight.word(light.gradual),
                       **drawn)

    # -- devices and logs ---------------------------------------------------------------------
    @app.get("/api/media")
    def media_list():
        lib = media.library()
        return jsonify(folders=lib, used=sum(f["bytes"] for f in lib["uploaded"]),
                       limits={"file": media.MAX_UPLOAD, "library": media.MAX_LIBRARY},
                       types=sorted(media.IMAGES | media.VIDEOS))

    @app.post("/api/media")
    def media_upload():
        request.max_content_length = media.MAX_UPLOAD + 64 * 1024  # this route only: room for one file
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            abort(400, "choose a file to upload")
        try:
            name = media.save_upload(upload.filename, upload.stream)
        except ValueError as error:
            return jsonify(error=f"Couldn't add {upload.filename}: {error}."), 422
        preview_style.cache_clear()   # a new file may reuse a deleted one's name: never show the old picture
        logging.getLogger("bongo.web").info("media uploaded: %s", name)
        return jsonify(ok=True, name=name), 201

    @app.delete("/api/media/<path:name>")
    def media_delete(name):
        in_use = [where for where, file in media_uses(load()) if file == name]
        if in_use:
            return jsonify(error=f"{name} is still used by {', '.join(in_use)}; change that first."), 409
        try:
            media.delete(name)
        except PermissionError as error:
            abort(403, str(error))
        except FileNotFoundError:
            abort(404, "no such file")
        preview_style.cache_clear()
        logging.getLogger("bongo.web").info("media deleted: %s", name)
        return jsonify(ok=True)

    @app.get("/api/devices")
    def devices():
        me = pairing.check(request.cookies.get(COOKIE))
        return jsonify([{k: d[k] for k in ("id", "name", "paired", "seen")} | {"me": d["id"] == me["id"]}
                        for d in pairing.devices()])

    @app.delete("/api/devices/<device_id>")
    def remove_device(device_id):
        gone = next((d for d in pairing.devices() if d["id"] == device_id), None)
        if gone and gone.get("scope") == "matrix" and gone.get("peer") and playdates is not None:
            playdates.unlink(gone["peer"])   # another Matrix's: the playdate link goes with it (and it is told)
        who = (pairing.check(request.cookies.get(COOKIE)) or {}).get("name")
        removed = pairing.remove(device_id)
        if removed:
            unpaired(gone or {"id": device_id}, f"by {who or 'a paired browser'}")
        return jsonify(ok=removed)

    @app.get("/api/logs")
    def get_logs():
        since = number(request.args.get("since", 0), 0, 1e12, "since")
        return jsonify([r for r in logs.all() if r["t"] > since])

    @app.get("/api/logs/download")
    def download_logs():
        """Logs > Download logs: one text file, what's kept on the card and this start's log (bongo/events.py)."""
        name = load().get("name") or "Bongo Matrix"
        text = events.download(Path(config_path).parent, logs.all(), name=name)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "matrix"
        return Response(text, mimetype="text/plain", headers={
            "Content-Disposition": f'attachment; filename="{slug}-logs-{dt.date.today().isoformat()}.txt"'})

    # -- software updates (bongo/update.py): the dashboard only asks; a separate service installs --
    data_dir = Path(config_path).parent

    @app.get("/api/update")
    def update_info():
        config = load()
        url, branch = update.source(config)
        try:
            from bongo.schedule import Schedule
            sleeps = Schedule.from_config(config).sleeps
        except Exception:   # (a config that can't say: no sleep hours claimed)
            sleeps = False
        return jsonify(version=update.version(), label=version_label(branch), url=url, branch=branch, status=update.status(data_dir),
                       default_url=update.DEFAULT_URL, default_branch=update.DEFAULT_BRANCH,
                       known=update.known(config, data_dir),   # the last look's answer: nobody is asked here
                       auto=update.wanted(config), staged=update.staged(data_dir), offline=update.by_choice_offline(config),
                       sleeps=sleeps)

    @app.post("/api/update/check")
    def update_check():
        url, branch = update.source(load())
        here = update.version()
        try:
            newest = update.latest(url, branch)
        except Exception as error:  # offline, wrong address, no such branch...
            logging.getLogger("bongo.update").info("Check for updates failed: %s", update.logged(error))   # (git's own words, scrubbed)
            return jsonify(error=f"Couldn't check for updates: {update.why(error)}."), 502   # (plain words: never the address)
        try:
            update.note(newest, url, branch, data_dir)   # so the card (and the hub) know it without asking again
        except OSError as error:
            logging.getLogger("bongo.update").info("couldn't note the newest version: %s", update.logged(error))
        return jsonify(latest=newest, current=here and here["commit"], available=not here or newest != here["commit"])

    @app.post("/api/update")
    def update_now():
        if update.busy(data_dir):
            return jsonify(error="An update is already under way"), 409
        from bongo import power
        if power.pending():
            return jsonify(error="The Matrix is restarting: try again when it's back"), 409
        who = (pairing.check(request.cookies.get(COOKIE)) or {}).get("name")
        update.ask(who, data_dir)
        logging.getLogger("bongo.update").info("update requested by %s", who)
        return jsonify(ok=True), 202

    # -- colour order (Settings > Device > Colour order): red, green and blue bars on the panel while the box is open --
    colour_test = ColourTest()
    live.overlay = netname.chain(colour_test.overlay, live.overlay)

    @app.post("/api/panel/colour-test")
    def colour_test_set():
        if body().get("on"):
            colour_test.start()
        else:
            colour_test.stop()
        return jsonify(on=colour_test.on)

    # -- a way back from panel settings that blank the panel (Settings > Device > Advanced: panel) -------
    from bongo import panelguard
    panelguard.register(app, body, save_lock)
    timesync.register(app, body)   # Now > "Set the time from this phone" (bongo/timesync.py)

    # -- restart (Settings > Device > Restart, behind a confirmation) ---------------------------
    @app.post("/api/safe-start/leave")
    def safe_start_leave():
        """"Use my settings again": a safe start ends and the display restarts on the saved settings (what is read once at
        start, the panel and the network, is tried too). Where it can't restart itself it reloads the playlist in place."""
        from bongo import power
        if crashloop.current() is None:
            return jsonify(ok=False, error=notices.SAFE_NOT_ON), 409
        if not crashloop.leave(data_dir, "asked"):
            return jsonify(ok=False, error=notices.SAFE_CANT_LEAVE), 500
        if power.available() and not power.pending():
            power.restart("display", notices.LOG["restart_for_settings"])
            return jsonify(ok=True)
        live.apply_config()
        return jsonify(ok=True, restart_needed=restart_needed(load()))

    @app.post("/api/restart")
    def restart_now():
        from bongo import power
        what = body().get("what")
        if not isinstance(what, str) or what not in power.COMMANDS:   # (a list can't even be looked up)
            return jsonify(error=f"what: one of {', '.join(power.COMMANDS)}"), 422
        if not power.available():
            return jsonify(error="Restarting only works on the Matrix itself"), 409
        if update.busy(data_dir):
            return jsonify(error="An update is under way: it restarts the Matrix itself when it's done"), 409
        if power.pending():
            return jsonify(error="It's already restarting"), 409
        power.restart(what, (pairing.check(request.cookies.get(COOKIE)) or {}).get("name"))
        return jsonify(ok=True), 202

    # -- the logo (bongo/logo.py): the pages' icon, and a Matrix's badge on the hub. Open to all, like the page --
    @app.get("/logo.png")
    def logo_png():
        size = request.args.get("size", "32")
        size = int(size) if size.isascii() and size.isdigit() and len(size) < 6 else 32
        data = logo.png(request.args.get("style", "normal"), request.args.get("colour"), size,
                        request.args.get("tile", "0") not in ("0", "false", "no"))
        response = send_file(io.BytesIO(data), mimetype="image/png")
        response.headers["Cache-Control"] = "public, max-age=3600"
        response.set_etag(hashlib.sha1(data).hexdigest())
        return response.make_conditional(request)

    @app.get("/attribution/<name>")
    def attribution(name):
        """Logos data providers ask for (resources/media/attribution): OpenWeather's, in its Help and settings."""
        if name not in ATTRIBUTION_FILES or not (ATTRIBUTION / name).is_file():
            abort(404)
        response = send_from_directory(ATTRIBUTION, name, max_age=86400)
        return response

    # -- the page -----------------------------------------------------------------------------
    @app.get("/")
    @app.get("/<path:path>")
    def page(path="index.html"):
        if path.startswith("api/"):
            abort(404)
        target = STATIC / path
        if path in ("index.html", "setup") and (path == "setup" or setup_client()):
            return send_from_directory(STATIC, "setup.html")   # a phone on the setup hotspot gets the setup page
        if path == "hub" or (path == "index.html" and request.host.split(":")[0].lower() == "matrix.local"):
            return send_from_directory(STATIC, "hub.html")     # http://matrix.local: every Matrix on the network
        return send_from_directory(STATIC, path if target.is_file() else "index.html")

    return app
