"""The module contract. Every display module is a folder under bongo/modules/
that exposes one ``MODULE``. A module owns one or more *styles*: different looks
of the same idea (Lava Lamp: classic, metro). Nothing outside a module's folder
knows anything about it.
"""
from __future__ import annotations

import datetime as dt
import math
import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable, NamedTuple
from zoneinfo import ZoneInfo

from PIL import Image

from bongo.fonts import Fonts
from bongo.pets import Pet

API = 4   # the highest module API this Matrix has: what a module can count on from it (a manifest's "api").
#           2: ``Background``, ``Module.background``, ``home_connect`` and ``Context.module_settings`` (docs/MODULES.md,
#           "Background modules, controls and the home network").
#           3: pop-ups in a module's own look (``Panel.message(look=, data=)``, ``Style.popup_only``), ``Style.private``,
#           a page on the dashboard ("abilities": "page", ``Background.page_*``) and the Matrix's web address
#           ("address", ``Panel.address``); ``Panel.size`` and ``Panel.safe_area`` for every background task.
#           4: the "hardware" ability (bongo/abilities.py: readings, buttons, raw "gpio_in" and "i2c"), experimental,
#           and off on a Matrix until its owner switches Settings > Device > Hardware on


class Reading(NamedTuple):
    """A known kind of reading from a shared sensor on this Matrix (hardware-scoping.md, section 5): ``value`` (None if
    the last read failed), ``unit`` ("°C", "%", "hPa" or "lx"), ``at`` (when it was read: a timestamp, as
    ``time.time()``) and ``ok`` (False: the last read failed)."""
    value: float | None
    unit: str
    at: float
    ok: bool


SAMPLE_READINGS = {"temperature": 21.5, "humidity": 45.0, "pressure": 1013.0, "light": 300.0}   # what previews read


def sample_readings(kinds=None, given: dict | None = None) -> dict:
    """Readings for a preview: the samples (or ``given``: {kind: value}, ``bongo preview --reading``), read just now."""
    from bongo.hardware.rules import UNITS   # the known kinds (the pure rules, loaded only when asked)
    now = time.time()
    return {k: {"value": float((given or {}).get(k, SAMPLE_READINGS[k])), "unit": UNITS[k], "at": now, "ok": True}
            for k in (UNITS if kinds is None else kinds) if k in UNITS}


def clean_readings(raw) -> dict:
    """Readings as the Matrix sends them, kept only if they are the right shape: {kind: {"value", "unit", "at", "ok"}}."""
    from bongo.hardware.rules import UNITS
    out = {}
    for kind, r in (raw.items() if isinstance(raw, dict) else ()):
        if kind not in UNITS or not isinstance(r, dict):
            continue
        value, at = r.get("value"), r.get("at")
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)):
            continue
        if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
            continue
        ok = r.get("ok") is True and value is not None
        out[kind] = {"value": None if value is None else float(value), "unit": UNITS[kind], "at": float(at), "ok": ok}
    return out


class HardwareError(OSError):
    """Direct access to a device didn't work (hardware-scoping.md, section 6). An ``OSError``; its words
    (``str(error)``) say why, in a few words fit for the module's status line: "refused", "the bus is busy", "timed
    out", "no answer", "hardware unavailable", "hardware is off", "too many requests", "too big", "too noisy" (an input
    firing over 200 times a second is ignored for 10 seconds), "paused for 30 minutes: it kept the bus busy", "one
    request at a time", "not on a preview", "only from a background task" or "one I2C call from stop, at most".
    ``reason`` is the same as a short key ("refused", "busy", "off"...)."""

    def __init__(self, reason: str, text: str | None = None):
        super().__init__(text or reason)
        self.reason = reason


class Hardware:
    """``Background.hw``: the devices this module asked for in bongo-module.json ("abilities": {"hardware": {"gpio_in":
    [...], "i2c": [...]}}) and its owner agreed to with the second tick and wired to a pin or an address in its card. By
    the module's own names ("door", "co2"), never a pin or an address. Only from its background task (``start``,
    ``tick``, ``press``, ``settings_changed``; from ``stop``, one I2C call and nothing else, so a sensor can be told to
    stop or sleep): a call from a screen raises ``HardwareError``. That check is a guard-rail in the module's own
    process, which its code could get round; the broker's grants, limits and 1 s deadline are what is enforced.
    Experimental, untested on real hardware."""

    def value(self, name: str) -> int:
        """The input's level now: 1 (high) or 0 (low). ``HardwareError`` if it can't be read."""
        return _hardware_call("gpio_value", name)["value"]

    def events(self, name: str) -> list[dict]:
        """The input's edges since the last call, oldest first: [{"edge": "rising" | "falling", "at": when (a timestamp,
        as ``time.time()``)}]. At most the last 64 are kept; edges closer than 5 ms are one (debounced). ``HardwareError``
        if they can't be had, "too noisy" for 10 seconds after it fired over 200 times in a second."""
        return _hardware_call("gpio_events", name)["events"]

    def i2c(self, name: str) -> "I2CDevice":
        """One I2C device it asked for ("i2c": [{"name": "co2", ...}]), at the address its owner chose in its card: an
        ``I2CDevice``. Nothing is asked here; each of the device's calls is one transaction. Experimental, untested on
        real hardware."""
        return I2CDevice(name)


class I2CDevice:
    """``self.hw.i2c(name)``: one I2C device on this Matrix's bus, by the module's own name. Each call is one
    transaction (plain 7-bit messages, to its own address only), from the background task only, and may raise
    ``HardwareError``: "refused", "the bus is busy", "timed out", "no answer" (nothing answered at its address),
    "hardware unavailable", "too many requests" (over 5 a second, or over its share of the bus), "too big" (over 32
    bytes written or 64 read) or "paused for 30 minutes: it kept the bus busy". A call holds the bus for 1 s at most;
    while it waits, the module's own screen stays on its last frame. Experimental, untested on real hardware."""

    MOST_WRITE, MOST_READ = 32, 64

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return f"I2CDevice({self.name!r})"

    def write(self, data: bytes) -> None:
        """Write ``data`` (1 to 32 bytes) to the device."""
        self._call(_i2c_bytes(data), 0)

    def read(self, n: int) -> bytes:
        """Read ``n`` bytes (1 to 64) from the device."""
        return self._call(b"", _i2c_count(n))

    def write_read(self, data: bytes, n: int) -> bytes:
        """Write ``data`` (1 to 32 bytes), then read ``n`` bytes (1 to 64), as one transaction (a repeated start: how
        most chips are asked for a register or a command's answer)."""
        return self._call(_i2c_bytes(data), _i2c_count(n))

    def _call(self, data: bytes, n: int) -> bytes:
        return _hardware_call("i2c", self.name, write=data, read=n)["data"]


def _i2c_bytes(data) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise HardwareError("refused")                   # (bytes only: a str or a list of numbers isn't guessed at)
    data = bytes(data)
    if len(data) > I2CDevice.MOST_WRITE:
        raise HardwareError("too big")
    if not data:
        raise HardwareError("refused")
    return data


def _i2c_count(n) -> int:
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise HardwareError("refused")
    if n > I2CDevice.MOST_READ:
        raise HardwareError("too big")
    return n


def _hardware_call(op: str, name: str, **fields) -> dict:
    from bongo.sandbox import host
    return host.hardware_call(op, name, **fields)


_HARDWARE = Hardware()


def _reading(readings, kind: str, max_age: float | None) -> Reading | None:
    r = (readings or {}).get(kind)
    if not r:
        return None
    if max_age is not None and time.time() - r["at"] > max_age:
        return None
    return Reading(r["value"], r["unit"], r["at"], r["ok"])


def _known() -> bool:
    return True


@dataclass
class Context:
    """What the core hands every style: the canvas size and shared services."""
    width: int = 64
    height: int = 32
    tz: ZoneInfo | None = None
    rng: random.Random = field(default_factory=random.Random)
    fonts: Fonts = field(default_factory=Fonts)
    pet: Pet = field(default_factory=Pet)  # the Matrix's one pet (bongo/pets.py)
    home: dict | None = None  # the Matrix's location, set in Settings: {"name", "latitude", "longitude"}
    calendar: dict | None = None  # the Calendar screens' colour coding, set in Settings > Calendars (config.calendar_look)
    preview: bool = False  # True: a picture for the dashboard (possibly of a made-up moment), not the screen on the panel.
    #                        A module that keeps something going between frames must not let a preview move it on.
    module_settings: dict = field(default_factory=dict)  # an imported module's own settings (its card in Settings), if it has any
    readings: dict | None = None  # the known kinds it may read (hardware, module API 4): ``reading``
    popup: dict | None = None  # a pop-up's own look (``Panel.message(..., look=, data=)``): the ``data`` its background
    #                            task gave. None everywhere else: a screen, a preview, and the import's test screen
    clock_known: Callable[[], bool] = _known   # whether the Matrix's clock is set (the player's: bongo.timesync.known)

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.tz)

    def time_known(self) -> bool:
        """False while the Matrix's clock isn't set yet (bongo/timesync.py): a clock then shows "--:--". A preview
        always knows its moment."""
        if self.preview:
            return True
        try:
            return bool(self.clock_known())
        except Exception:   # (a clock that can't say counts as known: never a false --:--)
            return True

    def reading(self, kind: str, max_age: float | None = None) -> Reading | None:
        """The latest ``kind`` of reading ("temperature", "humidity", "pressure" or "light") from a sensor on this Matrix,
        if its bongo-module.json asks for it ("abilities": {"hardware": {"readings": [...]}}), Hardware is on and a
        sensor of that kind is set up: a ``Reading``, else None. ``max_age``: None too if it was read longer ago than
        that many seconds. Previews get samples (21.5 °C, 45 %, 1013 hPa, 300 lx)."""
        return _reading(self.readings, kind, max_age)

    def canvas(self, colour=(0, 0, 0)) -> Image.Image:
        return Image.new("RGB", (self.width, self.height), colour)


class Style:
    """One look of a module. Subclass it, set ``defaults``, implement ``render``."""
    defaults: dict = {}
    choices: dict = {}  # setting name -> allowed values, for settings with a fixed set
    limits: dict = {}  # setting name -> (lowest, highest) for a number setting; anything outside is refused
    swatches: dict = {}  # setting name -> {choice: [colours]}, so the dashboard shows each choice's colours
    basic: tuple = ()  # this style's settings shown up front in the dashboard; the rest sit under Advanced
    secrets: tuple = ()  # this style's settings that are secrets (a password, a token): never put in a backup (bongo/backup.py)
    group: str | None = None  # heading the dashboard files this style under (a Clock's "Digital", "Word"...)
    finished: bool = False  # set True in render to hand over to the next entry before its time is up
    busy: bool = False      # True: in the middle of something worth finishing (a line still scrolling); the
    #                         player keeps the screen up past its time until it isn't (at most player.OVERRUN)
    hand_over_at: float | None = None  # when the player means to hand over (a timestamp on ctx.now's clock): set by the
    #                            player, so a style knows not to start something new it would then have to finish
    stay: bool = False      # True while something is live (a timer running, a live event): the player keeps the screen
    #                         on past its time for as long as it is (at most player.STAY_MOST in any STAY_WINDOW, never
    #                         in the sleep hours; Next still moves on). hand_over_at is None meanwhile: no end in sight
    once: bool = False      # set by the player: play through once, then hand over (splash, boot screen)
    popup_only: bool = False   # True: only ever a pop-up in this module's own look (``Panel.message(..., look=)``): never
    #                            offered in Add a module, and refused in the playlist (bongo/popups.py)
    private: bool = False   # True while what it draws is for the panel only: the live picture, the dashboard's preview,
    #                         the hub and the import review get a padlocked stand-in instead, and the status says only
    #                         its module and look (bongo/popups.py). May be set on the class, or per frame in ``render``
    needs_clock: bool = False   # True: it shows the time and can't show "--:--" itself (a word clock): while the Matrix's
    #                             clock isn't set, the panel shows the core's "time not set" screen in its place (bongo/notset.py)
    fps: int = 30

    def __init__(self, ctx: Context, settings: dict):
        self.ctx = ctx
        self.settings = settings
        self.setup()

    def setup(self) -> None:
        """Optional one-off preparation (load fonts, pick a palette...)."""

    def render(self, now: dt.datetime) -> Image.Image:
        raise NotImplementedError

    def act(self, name: str) -> None:
        """Someone pressed one of the module's buttons (``Module.actions``) while this screen is on the panel.
        Called between frames: note what was asked and return at once; ``render`` shows it."""

    def press(self, name: str) -> None:
        """A short press of a real button wired to the Matrix, one the module asked for ("abilities": {"hardware":
        {"buttons": [{"name": ...}]}}), while this screen is on the panel (never in a preview). Called between frames:
        note it and return at once."""


class Panel:
    """What a background task may ask of the panel: ``Background.panel``. Each call only notes what is wanted;
    the Matrix does it when ``tick`` returns, and only if the module's bongo-module.json asked for that control
    ("abilities": "controls") and its owner agreed at import. Anything refused (not asked for, too often, a
    value that isn't right) is in ``refused`` at the next tick: [{"do": "sleep", "why": "..."}]."""
    MOST = 8   # asks per tick; any more are dropped

    def __init__(self):
        self.status: dict | None = None   # "status": {"asleep", "paused", "brightness", "brightness_by_hand", "screen", "module", "style"}
        self.refused: list = []
        self._asked: list = []
        # Given by the Matrix with every tick (module API 3), for any background task: ``size``, (width, height) of the
        # module area (what its screens draw at: the panel inside its safe area); ``safe_area``, {"top", "right",
        # "bottom", "left", "panel_width", "panel_height"}: the panel's whole size and the edges its frame hides; and,
        # for a module that asked for it ("abilities": {"address": true}), ``address``: the Matrix's web address, like
        # "kitchen.local" ("" otherwise). None and "" on a Matrix before that, and outside the Matrix.
        self.size: tuple | None = None
        self.safe_area: dict | None = None
        self.address: str = ""

    def _ask(self, do: str, **more) -> None:
        if len(self._asked) < self.MOST:
            self._asked.append({"do": do, **more})

    def sleep(self, minutes: float | None = None) -> None:
        """"sleep": Sleep now. ``minutes`` left out: until the sleep hours next start or end (a week, if there are none)."""
        self._ask("sleep", **({} if minutes is None else {"minutes": minutes}))

    def wake(self) -> None:
        """"sleep": Wake now."""
        self._ask("wake")

    def brightness(self, value: int | None) -> None:
        """"brightness": 1 to 100, as if set by hand; None: back to the Matrix's own."""
        self._ask("brightness", value=value)

    def pause(self) -> None:
        """"playback"."""
        self._ask("pause")

    def resume(self) -> None:
        """"playback"."""
        self._ask("resume")

    def next(self) -> None:
        """"playback": on to the next screen."""
        self._ask("next")

    def message(self, text: str, title: str = "", seconds: float = 10, look: str | None = None,
                data: dict | None = None) -> None:
        """"message": a few words on the panel (up to 120 characters, a title up to 40) for 3 to 30 seconds.
        ``look``: one of this module's own styles to show it in (a pop-up: usually one with ``popup_only``), which
        gets ``data`` (a small JSON object, up to 2 KB) as ``self.ctx.popup``. If that look fails, raises or takes too
        long, the panel shows ``title`` and ``text`` instead, for as long as they take to read: so they must say it all
        on their own. At most 10 in ten minutes, never in the sleep hours; a refusal says why in ``refused``."""
        more = {} if look is None and data is None else {"look": look, "data": data}
        self._ask("message", text=text, title=title, seconds=seconds, **more)


class Page:
    """``Background.page``: the module's page on the dashboard (bongo-module.json: "abilities": {"page": {"file":
    "page.html", "title": "..."}}, module API 3). ``send`` notes a message for the pages open now; the Matrix passes it
    on when the call it was made in (``tick``, ``page_opened``, ``page_message``...) returns."""
    MOST_BYTES = 8192   # a message to a page, as JSON in UTF-8: anything bigger is dropped
    MOST = 64           # messages noted in one call; any more are dropped
    RATE = 10           # messages a second the Matrix passes on for a module (20 at once): past that they are dropped

    def __init__(self):
        self._out: list = []
        self.dropped = 0   # how many were dropped here (too big, not JSON, too many in one call): never an error

    def send(self, data, to: str | None = None) -> bool:
        """Send ``data`` (anything JSON can carry: usually a dict) to every page of this module open now, or, with
        ``to``, to the pages of that one phone or computer (``sender["device"]``). At most 8 KB as JSON, and at most
        10 a second for the module (20 at once): over a limit it is dropped, never an error. Pages of other modules
        never get it. False when it was dropped here."""
        import json
        try:
            text = json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            text = None
        if (text is None or len(text.encode("utf-8")) > self.MOST_BYTES or len(self._out) >= self.MOST
                or (to is not None and not isinstance(to, str))):
            self.dropped += 1
            return False
        self._out.append({"data": json.loads(text), **({"to": to} if to is not None else {})})
        return True


class Background:
    """An imported module's work that carries on while none of its screens is on the panel: pass the class as
    ``Module(background=...)`` and ask for it in bongo-module.json ("abilities": {"background": true}).
    It runs in the module's own process, started when the module is switched on and stopped when it is switched
    off or removed. ``tick`` is called every ``every`` seconds and must come back quickly: one that takes over
    5 seconds is taken for a hang, and the module's process is stopped and started again a little later."""
    every: float = 5          # seconds between ticks (1 to 3600)

    def __init__(self, settings: dict, panel: Panel):
        self.settings = settings      # the module's own settings (its card in Settings), secrets included
        self.panel = panel
        self.page = Page()            # its page on the dashboard, if it asked for one: ``page.send``
        self._status = None
        self._readings: dict = {}     # (given with each tick: ``reading``)

    def start(self) -> None:
        """Once, before the first tick."""

    def tick(self, now: dt.datetime) -> None:
        """Every ``every`` seconds. Do a little and return."""

    def settings_changed(self) -> None:
        """``self.settings`` has just changed (someone saved the module's card)."""

    def page_opened(self, sender: dict) -> None:
        """A paired phone or computer has opened the module's page (module API 3). ``sender``: {"device": an id for
        that browser, the same each time and only for this module, "name": the name it was paired with}. One browser
        may have it open more than once (two tabs): each is opened and closed on its own."""

    def page_closed(self, sender: dict) -> None:
        """One of the pages ``page_opened`` told of has gone (closed, its browser unpaired, the module switched off)."""

    def page_message(self, sender: dict, data) -> None:
        """A page sent ``data`` (JSON, at most 2 KB; at most 20 a second from one browser and 60 for the module: past
        that, messages are dropped before they get here). Check it: the page is the module's own, but whoever has the
        browser may send anything. Answer with ``self.page.send(..., to=sender["device"])``."""

    def reading(self, kind: str, max_age: float | None = None) -> Reading | None:
        """As ``Context.reading``: the latest reading of ``kind`` from a sensor on this Matrix, or None."""
        return _reading(self._readings, kind, max_age)

    @property
    def hw(self) -> Hardware:
        """Its devices, by its own names (raw ``gpio_in`` inputs: ``self.hw.events("door")``, ``self.hw.value("door")``;
        an ``i2c`` device: ``self.hw.i2c("co2").write_read(...)``). See ``Hardware``; every call may raise
        ``HardwareError``."""
        return _HARDWARE

    def press(self, name: str) -> None:
        """A short press of one of its real buttons while none of its screens is on the panel: called just before the
        next ``tick``. (While one is, that screen's ``Style.press`` gets it.)"""

    def stop(self) -> None:
        """The module is being switched off, removed or updated, or the Matrix is stopping: say goodbye (close a
        connection, tell the far end you are going) in at most 2 seconds. Past that the process is stopped
        anyway. Not called after a crash or a hang. The panel controls can't be used from here. One I2C call may be
        made (``self.hw.i2c(name)``: to tell a sensor to stop measuring or sleep), with the usual 1 s deadline; any
        other hardware call raises ``HardwareError``."""

    def report(self, text: str, ok: bool = True) -> None:
        """The module's one-line status in the dashboard ("Connected", or what's wrong in a few words: up to 80
        characters). ``ok`` False shows it with the amber dot. "" takes it away."""
        self._status = {"text": str(text), "ok": bool(ok)}


def home_connect(timeout: float = 5.0):
    """A connected TCP socket to the one home-network address this module's owner typed into its settings
    (bongo-module.json: "abilities": {"home_address": {"ports": [...]}}). There is nothing to pass: the Matrix
    dials the address and port in the settings, and nothing else on the home network can be reached. Raises
    OSError (PermissionError when it isn't allowed, with the reason) if it can't. For TLS, wrap the socket."""
    from bongo.sandbox import host
    return host.home_connect(timeout)


ID = re.compile(r"[a-z0-9_]{1,40}")   # a style or a module id in page_links: what the dashboard's /modules/<id> route takes
SETTINGS_PAGE_SCRIPT = re.compile(r"[a-z0-9_-]+\.js")   # a file name in the dashboard's js folder, never a path
SETTINGS_PAGE_TEXT = {"title": 40, "card": 40, "blurb": 300}   # the words a page declares, and the most of each


def settings_page_problems(page) -> list[str]:
    """What is wrong with a module's ``settings_page`` (none: fine). Only these keys, only plain words (the dashboard
    shows them as text, never as markup) and a script that is a bare file name."""
    if page is None:
        return []
    if not isinstance(page, dict) or set(page) - {"script", *SETTINGS_PAGE_TEXT} or not {"title", "script"} <= set(page):
        return ["settings_page: an object with title and script, and optionally card and blurb"]
    out = []
    if not isinstance(page["script"], str) or not SETTINGS_PAGE_SCRIPT.fullmatch(page["script"]):
        out.append("settings_page.script: a file name like petpage.js")
    for key, most in SETTINGS_PAGE_TEXT.items():
        if key in page and (not isinstance(page[key], str) or not page[key].strip() or len(page[key]) > most
                            or re.search(r"[<>&\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]", page[key])):
            out.append(f"settings_page.{key}: plain words, up to {most} characters, with no < > or & and no control or text-direction characters")
    return out


@dataclass(frozen=True)
class Module:
    id: str
    name: str
    styles: dict[str, type[Style]]
    defaults: dict = field(default_factory=dict)
    description: str = ""
    choices: dict = field(default_factory=dict)
    # ``limits={"blob_count": (1, 24)}``: the lowest and highest a number setting may be. A number that
    # could stall or crash the panel needs one; the dashboard's slider and number box keep to it too.
    limits: dict = field(default_factory=dict)
    # Overlays are styles drawn *over* whatever is playing (see bongo/overlays.py). Their
    # render returns an RGBA frame where transparent pixels let the module underneath show.
    overlays: dict[str, type[Style]] = field(default_factory=dict)
    # Optional extra checks on the merged settings. ``check`` is quick and runs on every
    # validation (raise ValueError). ``verify`` may use the network and runs only when the
    # dashboard saves new settings; it returns a list of problems (empty = fine).
    check: Callable[[dict], None] | None = None
    # ``migrate`` updates one entry's saved settings from an older Bongo, in place, before unknown
    # settings are dropped (``config.tidy``); returns notes for the log.
    migrate: Callable[[dict], list[str]] | None = None
    verify: Callable[[dict], list[str]] | None = None
    # ``verify_parts(settings) -> list``: the things in the settings that ``verify`` checks, one by one (News: its
    # feeds' addresses; they must be hashable). With it, ``verify(settings, parts)`` is called only with the parts
    # that no screen of this module in the saved config already has, and not at all when there are none: a part
    # accepted once isn't checked again, whatever else about the screen changes. Without it, ``verify(settings)``
    # runs whenever anything in a screen's settings is new.
    verify_parts: Callable[[dict], list] | None = None
    # Dashboard hints. ``basic``: the few settings most people change, shown up front; the rest
    # go under "Advanced settings". Leave it empty to show everything. ``item_fields``: for a
    # list-of-entries setting, the fields of one entry, so it gets a form instead of raw JSON:
    # {"items": [{"name": "title", "type": "text", "label": "Title"}, ...]}. Field types: text,
    # longtext, date, time, days, colour; ``"more": True`` tucks a field under the entry's "More".
    basic: tuple = ()
    item_fields: dict = field(default_factory=dict)
    # ``places={"location": ("latitude", "longitude")}``: the dashboard turns that setting into a place
    # search; picking a result fills in the name and both coordinates together. Such a module also has
    # ``own_location=False`` in its defaults: until a screen is given its own place, it uses the
    # Matrix's location from Settings (``Context.home``), see ``homed``.
    places: dict = field(default_factory=dict)
    # ``suggestions={"feeds": [{"name": "BBC Top Stories", "value": "https://...", "group": "BBC"}]}``:
    # ready-made values for a list setting, offered as one-tap "Quick add" picks in the dashboard.
    suggestions: dict = field(default_factory=dict)
    # ``word_filters={"feeds": "/api/rss/filtered"}``: each entry of that list setting may carry word filters: it is
    # then saved as {"url": the entry, "only": "words, ...", "never": "words, ..."} in place of the plain entry (both
    # forms are valid; the module's ``check`` and its own code read either). The dashboard shows the two boxes under
    # each entry and asks that route (POST {name: the list}) how many get through.
    word_filters: dict = field(default_factory=dict)
    # ``choice_names={"holidays": {"labels": {"eid_al_fitr": "Eid al-Fitr"}, "groups": {"eid_al_fitr": "Islamic"}}}``:
    # how the dashboard words a choice setting's values, and the headings it groups them under.
    choice_names: dict = field(default_factory=dict)
    # ``marks={"text_speed": [[25, "Slow"], [50, "Normal"]]}``: named points along a number setting's slider in
    # the dashboard (it can still be set anywhere between its limits; the slider snaps to a mark it's dragged near).
    marks: dict = field(default_factory=dict)
    # ``renames={"old_module": {"old_style": "new_style", None: "style for entries without one"}}``:
    # entries saved for a module that has since moved into this one (config.tidy rewrites them).
    renames: dict = field(default_factory=dict)
    # ``help``: a step-by-step guide behind a Help button, for a module that needs something set up
    # away from the Matrix (an account, a developer app, a web address). See ``bongo.schema.HELP_KEYS``:
    # {"title": ..., "intro": ..., "steps": [...], "tips": [...], "links": [{"label", "url" | "route"}],
    # "required": True if it shows nothing until this is done}.
    # Text inside `backticks` is shown as something to copy, with a Copy button.
    help: dict | None = None
    # ``extend(settings, ctx)``: settings filled in from outside the entry as a screen starts (the
    # Calendar adds the showings of your linked calendars, bongo.calendars). Returns new settings.
    extend: Callable[[dict, Context], dict] | None = None
    # ``actions={"feed": "Feed"}``: buttons the dashboard shows while one of this module's screens is on the
    # panel (name -> the words on the button). Pressing one calls that screen's ``Style.act(name)``. Always
    # optional extras: a screen must be complete with nobody pressing anything. See ``bongo.schema.actions``.
    actions: dict = field(default_factory=dict)
    # ``notes={"step_hours": "Rounded to the forecast's 3-hour steps."}``: a short line the dashboard shows
    # under a setting, for one whose effect isn't what its name alone suggests.
    notes: dict = field(default_factory=dict)
    # ``trouble()``: what stops every screen of this module showing anything right now, in a few words
    # ("Add your OpenWeather API key"), or None. The dashboard shows it on those screens, beside the
    # Help guide; the screens themselves hand over at once meanwhile.
    trouble: Callable[[], str | None] | None = None
    # ``secrets=("token",)``: shared settings that are secrets (a password, a token). They are never put in a
    # backup (bongo/backup.py); a style lists its own in ``Style.secrets``.
    secrets: tuple = ()
    # ``needs(settings)``: what a screen with these settings needs that is kept outside its settings and that
    # this Matrix doesn't have (a key, a sign-in, a link), with where to add it, as the end of the sentence
    # "3 Weather screens need ...": "an OpenWeather key: skipped until you add one in Settings › Weather".
    # None: nothing. Asked when a backup is restored, since none of those are ever in one.
    needs: Callable[[dict], str | None] | None = None
    # ``background``: a ``Background`` class, for an imported module that keeps working while none of its
    # screens is on the panel (it may then have no styles at all). See docs/MODULES.md.
    background: type | None = None
    # ``settings_page={"title": "Pet", "script": "petpage.js", "blurb": "..."}``: a page of the dashboard for what is
    # the same for every screen of this module, served at /modules/<id> and reached from the module's row in
    # Settings > Modules. ``script``: a file in the dashboard's js folder that exports ``render(view)``; ``card``: the
    # title of the card its screens' editors show, ``blurb``: what that card says (plain words; checked above). Only for
    # a module that comes with the Matrix. ``page_links`` below.
    settings_page: dict | None = None
    # ``page_links={"pet": "pet"}``: this module's style "pet" also shows another module's settings-page card in its
    # editor (the Clock's Pet style uses the Pet module's pet), so it is one tap from there to that page.
    page_links: dict = field(default_factory=dict)

    def __post_init__(self):
        if not isinstance(self.page_links, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and ID.fullmatch(k) and ID.fullmatch(v) for k, v in self.page_links.items()):
            raise ValueError(f"{self.id}: page_links: {{style: module id}}, both made of a-z, 0-9 and _ (up to 40 characters)")
        if problems := settings_page_problems(self.settings_page):
            raise ValueError(f"{self.id}: {'; '.join(problems)}")

    @property
    def default_style(self) -> str | None:
        # (None: a module with no screens, only a background task, or only pop-up looks: Style.popup_only)
        return next((name for name, cls in self.styles.items() if not getattr(cls, "popup_only", False)), None)

    def settings_for(self, style: str | None = None, overrides: dict | None = None,
                     overlay: bool = False) -> dict:
        """Module defaults <- style defaults <- user overrides. Unknown keys, wrong types and
        values outside a setting's ``choices`` are errors, so typos surface early."""
        from bongo.schema import check

        style_cls = self._style(style, overlay)
        merged = {**self.defaults, **style_cls.defaults}
        unknown = set(overrides or {}) - set(merged)
        if unknown:
            raise ValueError(f"{self.id}: unknown setting(s) {sorted(unknown)}")
        choices = {**self.choices, **style_cls.choices}
        limits = {**self.limits, **style_cls.limits}
        for name, value in (overrides or {}).items():
            try:
                check(name, merged[name], value, choices.get(name), limits.get(name))
            except ValueError as error:
                raise ValueError(f"{self.id}: {error}") from None
            if name in self.item_fields and isinstance(value, list) and not all(isinstance(v, dict) for v in value):
                raise ValueError(f"{self.id}: {name}: every entry must be an object")
        merged.update(overrides or {})
        if self.check:
            try:
                self.check(merged)
            except ValueError as error:
                raise ValueError(f"{self.id}: {error}") from None
        return merged

    def create(self, style: str | None = None, settings: dict | None = None,
               ctx: Context | None = None, overlay: bool = False) -> Style:
        ctx = ctx or Context()
        settings = self.settings_for(style, self.secreted(self.homed(settings, ctx.home)), overlay)
        cls = self._style(style, overlay)
        if self.secrets or getattr(cls, "secrets", ()):   # what it is handed is never to be in the log (bongo/standins.py)
            from bongo import standins
            standins.hush(settings.get(n) for n in (*self.secrets, *cls.secrets))
        return cls(ctx, self.extend(settings, ctx) if self.extend else settings)

    def homed(self, settings: dict | None, home: dict | None) -> dict | None:
        """``settings`` with the Matrix's location (``home``) in each place setting, unless this screen
        has its own (``own_location``), or no location is set (then its own settings, or the defaults)."""
        if not self.places or not home or (settings or {}).get("own_location"):
            return settings
        out = dict(settings or {})
        for name, (lat, lon) in self.places.items():
            out[name], out[lat], out[lon] = home["name"], home["latitude"], home["longitude"]
        return out

    def secreted(self, settings: dict | None) -> dict | None:
        """``settings`` with this module's shared secrets filled in. A secret every screen of the module shares
        (``secrets`` on the Module: an API key) is kept once for the module, in a private file and never with a
        screen (bongo/private.py); one that is a look's own (``Style.secrets``) is already among its screen's
        settings (bongo/standins.py). Either way a screen finds it in ``self.settings``."""
        if not self.secrets:
            return settings
        from bongo import private

        kept = private.secrets_of(self)
        return {**(settings or {}), **kept} if kept else settings

    def _style(self, style: str | None, overlay: bool = False) -> type[Style]:
        kinds = self.overlays if overlay else self.styles
        name = style or (next(iter(kinds), None) if overlay else self.default_style)
        if not isinstance(name, str) or name not in kinds:   # (a hand-edited name can be a list, which can't be looked up)
            kind = "overlay" if overlay else "style"
            raise ValueError(f"{self.id}: no {kind} {name!r} (have {sorted(kinds)})")
        return kinds[name]
