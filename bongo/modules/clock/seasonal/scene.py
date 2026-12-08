"""What every Seasonal clock scene shares: where it is in the year and the day, the time either side of the subject
(or small in the top corners, or not at all), and drawing the shared visitors (the robin on its perch, butterflies).

A scene is a 64 x 32 picture on a black background with its subject in the middle, pasted in the middle of the
panel at every size. Each scene's own look is a subclass: it sets ``left``/``right`` (the subject's drawn extent,
for the time) in ``setup`` and draws itself in ``render``.
"""
from __future__ import annotations

import datetime as dt
from functools import lru_cache

from PIL import Image, ImageChops

from bongo import sprites
from bongo.colours import rgb
from bongo.holidays.sky import sunrise_sunset
from bongo.module import Style

from ..common import HOURS, thick
from . import sky, visits
from .season import mix, unit

W, H = 64, 32
DUSK = 60 * 60          # how long dusk and dawn last either side of sunset and sunrise (s)
NIGHT, FOG = 0.72, 0.7  # how bright a scene is at night, and in fog
SNOW_LYING = (226, 234, 250)
LONDON = (51.5, -0.13)  # where the sun is worked out for when the Matrix has no location
COMMON_DEFAULTS = {"hemisphere": "auto", "show_time": True, "time_place": "sides", "hours": "24",
                   "time_colour": "#FFF4DE", "weather": True, "wildlife": True}
COMMON_CHOICES = {"hemisphere": ["auto", "north", "south"], "time_place": ["sides", "corners"], "hours": HOURS}


def lit(img: Image.Image | None) -> dict:
    """{(x, y): (r, g, b)} for every pixel drawn on a layer, placed bottom-centre on the 64 x 32 scene."""
    if img is None:
        return {}
    ox, oy = (W - img.width) // 2, H - img.height
    px = img.load()
    return {(x + ox, y + oy): px[x, y][:3] for y in range(img.height) for x in range(img.width) if px[x, y][3] and 0 <= x + ox < W and 0 <= y + oy < H}


@lru_cache(maxsize=8)
def sun(day: dt.date, lat: float, lon: float, tz) -> tuple[float, float]:
    """Sunrise and sunset as seconds after midnight (6:00 and 18:00 where the sun doesn't rise or set)."""
    try:
        rise, set_ = sunrise_sunset(day, lat, lon, tz or dt.timezone.utc)
    except (ValueError, ZeroDivisionError):
        return 6 * 3600.0, 18 * 3600.0
    return (rise.hour * 3600 + rise.minute * 60.0), (set_.hour * 3600 + set_.minute * 60.0)


def coord(home: dict | None, key: str, default: float) -> float:
    """A latitude or longitude from the Matrix's location, or ``default`` if it isn't there or isn't a number."""
    try:
        return float((home or {}).get(key, default))
    except (TypeError, ValueError):
        return default


def load_art(names) -> dict:
    """{name: Sprite or None} for drawings a scene can do without (a visitor whose drawing is missing stays away)."""
    out = {}
    for name in names:
        try:
            out[name] = sprites.load(name)
        except (FileNotFoundError, ValueError):
            out[name] = None
    return out


class SeasonalScene(Style):
    """A Seasonal clock scene: through the year and the day, with its weather and its visitors."""
    group = "Seasonal"
    fps = 10
    left, right = 24, 40            # the subject's drawn extent on the 64 x 32 scene (the time keeps clear of it)
    perch = (21, 13)                # where the robin stands, if the scene has one
    bottom_short = False            # on a panel under 32 rows: show the scene's bottom (True) or its top
    band = (20, 27)                 # the rows butterflies keep to
    show_off: str | None = None     # "See it where it's used": this visitor is always there

    def setup_common(self) -> None:
        s = self.settings
        self.big, self.small = self.ctx.fonts("5x7"), self.ctx.fonts("tom-thumb")
        self.ink = rgb(s["time_colour"])

    # -- where we are in the year, and in the day ---------------------------------------------------
    def hemisphere(self) -> str:
        h = self.settings["hemisphere"]
        if h in ("north", "south"):
            return h
        return "south" if coord(self.ctx.home, "latitude", LONDON[0]) < 0 else "north"

    def sun(self, now: dt.datetime) -> tuple[float, float]:
        """Sunrise and sunset at ``now``'s date (seconds after midnight), at the Matrix's location (London if none)."""
        home = self.ctx.home
        return sun(now.date(), coord(home, "latitude", LONDON[0]), coord(home, "longitude", LONDON[1]), now.tzinfo)

    def light(self, now: dt.datetime) -> tuple[bool, bool]:
        """(night, dusk or dawn) at ``now``, by the sun at the Matrix's location (London if none is set)."""
        return self.light_at(now, now.hour * 3600 + now.minute * 60 + now.second)

    def light_at(self, now: dt.datetime, s: float) -> tuple[bool, bool]:
        """(night, dusk or dawn) at ``s`` seconds after midnight on ``now``'s day."""
        rise, set_ = self.sun(now)
        night = s < rise or s >= set_
        return night, abs(s - rise) < DUSK or abs(s - set_) < DUSK

    # -- the shared visitors ---------------------------------------------------------------------------
    def visitors(self, now, *args) -> list:
        """The scene's own visits at ``now`` (each scene sets this)."""
        return []

    def visits(self, now, *args) -> list:
        """What visits now: the one "See it where it's used" holds on, none with wildlife off, else the scene's."""
        shown = self.shown_off()
        if shown is not None:
            return shown
        if not self.settings["wildlife"]:
            return []
        return self.visitors(now, *args)

    def shown_off(self) -> list | None:
        """The visit "See it where it's used" asks for (always there), or None: the scene's own visits."""
        if not self.show_off:
            return None
        who, *more = self.show_off.split(":")
        if who == "butterfly":
            kind, flight = (more + ["brimstone", "chase"])[:2] if more else ("brimstone", "chase")
            kinds = (kind,) if flight in ("flutter", "settle") else (kind, kind) if flight == "chase" else (kind, kind, kind)
            return [visits.Visit("butterfly", 0, visits.LENGTH[flight][1], kinds=kinds, flight=flight)]
        return [visits.Visit(who, 0, 86400)]

    def visit_progress(self, visit, now, t) -> float | None:
        """How far into ``visit`` we are at ``now`` (0..1), or None; a shown-off one loops."""
        s = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
        return visit.at(s) if not self.show_off else (t % visit.length) / visit.length

    def robin(self, scene, visit, t, art) -> None:
        """The robin on ``self.perch``, looking about, with a hop as it lands."""
        if art is None:
            return
        fr = art.frame(1 if t % 3.3 < 0.4 else 0)
        foot = [x for x in range(fr.width) if fr.getpixel((x, fr.height - 1))[3]] or [fr.width // 2]
        hop = 1 if visit.length < 86400 and t % visit.length < 0.6 else 0
        x = self.perch[0] - round(sum(foot) / len(foot))
        scene.paste(fr, (x, self.perch[1] - fr.height - hop), fr)

    def butterflies(self, scene, visit, k, t, art: dict) -> None:
        """A butterfly visit ``k`` of the way through; ``art``: {kind: Sprite or None}."""
        for x, y, picture, kind in visits.butterfly_spots(visit, k, t, band=self.band):
            if a := art.get(kind):
                fr = a.frame(picture)
                scene.paste(fr, (x - fr.width // 2, y), fr)

    @staticmethod
    def glow(scene, art, spots, t) -> None:
        """Little lights (``spots``: (x, y, phase)) added onto the scene as light: fireflies, glow-worms."""
        layer = Image.new("RGB", scene.size)
        for x, y, phase in spots:
            fr = art.at(t + phase)
            layer.paste(fr.convert("RGB"), (x - fr.width // 2, y - fr.height // 2), fr)
        scene.paste(ImageChops.add(scene, layer))

    # -- the weather on the scene ----------------------------------------------------------------------
    @staticmethod
    def snow_on(px, tops: dict, cover: float = 0.85) -> None:
        """Snow lying on the top pixel of most columns (``tops``: {x: y})."""
        for x, y in tops.items():
            if unit("snow on", x) < cover:
                px[x, y] = SNOW_LYING

    @staticmethod
    def frost_on(px, tops: dict, colour, amount: float, skip=()) -> None:
        """Frost on the top pixel of each column: ``amount`` of the way to ``colour`` (not on ``skip``)."""
        for x, y in tops.items():
            if (x, y) not in skip:
                px[x, y] = mix(px[x, y], colour, amount)

    @staticmethod
    def darken(scene, night: bool, w):
        """The scene at night (and in fog) a little darker: (scene, how bright it was left)."""
        gain = NIGHT if night else 1.0
        if w.kind == "fog":
            gain *= FOG
        if gain < 1:
            scene = Image.eval(scene, lambda v: int(v * gain))
        return scene, gain

    @staticmethod
    def flash(scene, w, t):
        """Lightning catching everything drawn for a moment in a storm (the sky stays black)."""
        if 0 <= sky.strike(w, t) < 0.12:
            lit_ = scene.convert("L").point(lambda v: 255 if v else 0)
            scene = Image.composite(Image.blend(scene, Image.new("RGB", scene.size, (235, 240, 255)), 0.28), scene, lit_)
        return scene

    # -- the scene on the panel, and the time ----------------------------------------------------------
    def finish(self, scene, now, w, t, also_keep_out=None, before_time=None):
        """The scene on the panel with the time (if shown) and the weather drawn over both, never on the time.
        ``also_keep_out(x, y)``: more places the weather stays off, in scene rows and columns (they may run past the
        scene: below it on a tall panel). ``before_time(img, ox, oy, clear)``: draws on the whole panel before the
        time and the weather (flying birds), keeping off wherever ``clear(x, y)``; see ``paste_clear``."""
        img, ox, oy = self.place(scene)
        boxes = self.time_boxes(img, ox, oy, now) if self.settings["show_time"] else []
        clear = self.keep_out(boxes)
        if before_time:
            before_time(img, ox, oy, clear)
        weather_off = clear if also_keep_out is None else (lambda x, y: clear(x, y) or also_keep_out(x - ox, y - oy))
        sky.draw(img, w, t, weather_off)
        self.draw_time(img, boxes)
        return img

    @staticmethod
    def paste_clear(img, fr, x: int, y: int, clear) -> None:
        """Paste the picture ``fr`` on the panel at (x, y), leaving out its pixels wherever ``clear(x, y)``."""
        alpha = fr.getchannel("A")
        a = alpha.load()
        for v in range(fr.height):
            for u in range(fr.width):
                if a[u, v] and clear(x + u, y + v):
                    a[u, v] = 0
        img.paste(fr.convert("RGB"), (x, y), alpha)

    def origin(self, width: int, height: int) -> tuple[int, int]:
        """Where the 64 x 32 scene's top left goes on a ``width`` x ``height`` panel: in the middle; on a panel under
        32 rows, its top rows (or its bottom rows, for a scene with ``bottom_short``)."""
        return (width - W) // 2, (height - H) // 2 if height >= H else height - H if self.bottom_short else 0

    def place(self, scene: Image.Image):
        """The panel with the 64 x 32 ``scene`` pasted in the middle: (image, x, y of the scene)."""
        img = self.ctx.canvas()
        ox, oy = self.origin(img.width, img.height)
        img.paste(scene, (ox, oy))
        return img, ox, oy

    def time_boxes(self, img, ox, oy, now) -> list:
        """Where the hour and the minutes go: [(left, top, right, bottom, font, x, baseline, text, outline)]."""
        s = self.settings
        hour = now.hour if s["hours"] == "24" else (now.hour % 12 or 12)
        hh = f"{hour:02d}" if s["hours"] == "24" else str(hour)
        mm = f"{now.minute:02d}"
        known = self.ctx.time_known()
        if not known:   # (not set yet: -- either side, 2 px dashes; the scene keeps the day it was switched off)
            hh = mm = "--"
        left, right = self.left + ox, self.right + ox
        big, small = thick(self.big, not known), thick(self.small, not known)
        wh, wm = big.width(hh) - 1, big.width(mm) - 1
        if s["time_place"] == "sides" and left - 3 >= wh + 1 and img.width - right - 3 >= wm + 1:
            base = max(oy + 18, big.cap + 1)                # (a scene shown from its bottom on a short panel)
            xh = max(1, (left - 2 - wh) // 2)
            xm = right + 3 + max(0, (img.width - right - 3 - wm) // 2)
            return [(xh, base - big.cap, xh + wh, base, big, xh, base, hh, None), (xm, base - big.cap, xm + wm, base, big, xm, base, mm, None)]
        wh, wm = small.width(hh) - 1, small.width(mm) - 1
        base = small.cap + 1
        xm = img.width - 1 - wm
        clear = left > wh + 2 and right < xm - 2
        edge = None if clear else (0, 0, 0)        # over the subject: a black edge keeps it readable
        return [(1, base - small.cap, 1 + wh, base, small, 1, base, hh, edge), (xm, base - small.cap, xm + wm, base, small, xm, base, mm, edge)]

    @staticmethod
    def keep_out(boxes):
        """keep_out(x, y): True in or within 2 px of the time (where weather is never drawn)."""
        if not boxes:
            return lambda x, y: False
        return lambda x, y: any(a - 2 <= x <= b + 2 and c - 2 <= y <= e + 2 for a, c, b, e, *_ in boxes)

    def draw_time(self, img, boxes) -> None:
        for a, c, b, e, font, x, base, text, outline in boxes:
            font.draw(img, x, base, text, self.ink, outline=outline)
