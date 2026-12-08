"""Metro: the refreshed look. Wax rises and sinks like a real lamp, shaded with a soft
halo, anti-aliased edges and a hot core, under clean type with a soft dark halo."""
import math

import numpy as np
from PIL import Image, ImageFilter

from bongo.fonts import align_x, middle, names
from bongo.module import Style
from bongo.scroll import Scrolls

from ..common import date_text, hm, thick
from .field import field
from .glide import Glides
from .palettes import METRO, METRO_SWATCHES, enabled_custom, metro_from, rgb

SAMPLES = 2  # supersampling per axis for smooth edges


def _smooth(a, lo, hi):
    t = np.clip((a - lo) / (hi - lo), 0, 1)
    return t * t * (3 - 2 * t)


def fitting(fonts, font, text, width, baseline=None):
    """``font`` if ``text`` fits, else the first smaller bold font that does (e.g. HH:MM:SS). With a
    ``baseline`` it must also leave a clear row above its lit pixels when drawn there (a short panel)."""
    for f in (font, *map(fonts, ("9x18B", "9x15B", "7x13B", "6x13B", "6x10"))):
        if f.width(text) <= width - 2 and (baseline is None or top_row(f, text, baseline) >= 1):
            return f
    return f


def date_font(fonts, font, text, width, rows=None):
    """(font, fits) for the date: ``font``, or a smaller one that fits ``width`` as ``fitting`` does for the
    time. With ``rows`` (the room between the time and the date's baseline) it must be no taller than that,
    so it never runs into the time. If none fits the width, the biggest that fits the rows scrolls instead."""
    shrink = [f for f in (font, *map(fonts, ("9x18B", "9x15B", "7x13B", "6x13B", "6x10"))) if rows is None or f.cap <= rows]
    shrink = shrink or [f for f in map(fonts, ("5x7", "tom-thumb")) if f.cap <= rows] or [fonts("tom-thumb")]
    return next(((f, True) for f in shrink if f.width(text) <= width - 2), (shrink[0], False))


def top_row(font, text, baseline):
    """The first lit row of ``text`` drawn on ``baseline``."""
    scratch = Image.new("L", (font.width(text) + 2, baseline + 40))
    font.draw(scratch, 0, baseline + 20, text, 255)
    box = scratch.getbbox()
    return box[1] - 20 if box else baseline


class Metro(Glides, Scrolls, Style):
    BLOB_SETTINGS = ("blob_count", "speed")
    fps = 30
    choices = {"palettes": ["all", *METRO], "time_font": names(), "date_font": names()}
    swatches = {"palettes": METRO_SWATCHES}
    limits = {"blob_count": (1, 24), "speed": (0, 10), "glow": (0, 2), "text_halo": (0, 2),
              "time_y": (-64, 256), "date_y": (-64, 256)}
    basic = ("palettes",)
    defaults = dict(
        palettes=["magma"],       # "all" or names from palettes.METRO; enabled custom ones join in
        blob_count=4, speed=1.0,  # speed scales how fast the wax drifts
        glow=0.6,                 # halo strength around the wax, 0-1
        text_halo=0.75,           # how much the lava darkens around the text, 0-1
        time_font="10x20", date_font="5x7", time_y=None, date_y=None,  # None: fit the canvas
        date_format="%a %d %b", uppercase_date=True,
    )

    def setup(self):
        s, rng, w, h = self.settings, self.ctx.rng, self.ctx.width, self.ctx.height
        names = list(METRO) if s["palettes"] == "all" else s["palettes"]
        pool = [METRO[n] for n in names] + [
            metro_from(c["background"], c["wax"], c["highlight"]) for c in enabled_custom(s["custom_palettes"])]
        p = {k: np.array(rgb(v), float) for k, v in rng.choice(pool).items()}
        self.p = self.target = p
        # Each blob: lane, rise/sink period, phase, sway, size, breathing.
        self.blobs = [dict(
            x=w * (i + rng.uniform(0.2, 0.8)) / s["blob_count"],
            period=rng.uniform(18, 34), phase=rng.uniform(0, 2 * math.pi),
            sway=rng.uniform(2, 6), sway_period=rng.uniform(7, 13),
            r=rng.uniform(4.5, 6.5), breathe=rng.uniform(5, 9),
        ) for i in range(s["blob_count"])]
        n = SAMPLES
        self.ys, self.xs = (np.mgrid[0:h * n, 0:w * n] + 0.5) / n - 0.5
        self.rows = np.linspace(0, 1, h * n)[:, None, None]
        self.background = self._background(p)
        self.time_font, self.date_font = self.ctx.fonts(s["time_font"]), self.ctx.fonts(s["date_font"])

    def _positions(self, t):
        h = self.ctx.height
        for b in self.blobs:
            rise = math.sin(2 * math.pi * t / b["period"] + b["phase"])
            yield (b["x"] + b["sway"] * math.sin(2 * math.pi * t / b["sway_period"] + b["phase"]),
                   h / 2 - rise * (h / 2 + 2),
                   b["r"] * (1 + 0.15 * math.sin(2 * math.pi * t / b["breathe"])))

    def _background(self, p):
        return (1 - self.rows) * p["bg_top"] + self.rows * p["bg_bottom"]

    def colours_now(self):
        """The palette as last shown: where a screen after this one glides from."""
        if getattr(self, "_glide", None) and self._glide[2] is None:   # never drawn: still the one before's
            return self._glide[0]
        return self.p

    def render(self, now):
        k, start = self.glide(now, self.target)
        if start is not None or self.p is not self.target:   # gliding (or just finished): this frame's palette
            self.p = self.target if start is None else {key: start[key] + (v - start[key]) * k for key, v in self.target.items()}
            self.background = self._background(self.p)
        s, p = self.settings, self.p
        g = field(self.xs, self.ys, self._positions(now.timestamp() * s["speed"]))[..., None]
        halo = s["glow"] * _smooth(g, 0.12, 0.95)
        colour = self.background * (1 - halo) + p["glow"] * halo
        heat = np.clip((g - 1) / 1.6, 0, 1)
        wax = np.where(heat < 0.45, p["edge"] + (p["mid"] - p["edge"]) * heat / 0.45,
                       p["mid"] + (p["core"] - p["mid"]) * (heat - 0.45) / 0.55)
        body = _smooth(g, 0.88, 1.08)
        colour = colour * (1 - body) + wax * body
        n = SAMPLES
        h, w = self.ctx.height, self.ctx.width
        pixels = colour.reshape(h, n, w, n, 3).mean(axis=(1, 3))
        img = Image.fromarray(pixels.clip(0, 255).astype(np.uint8), "RGB")

        show_date = s["show_date"] and h >= 26  # too short for both lines: the time wins
        date_y = s["date_y"] if s["date_y"] is not None else h - 3
        if s["time_y"] is not None:
            time_y = s["time_y"]
        else:
            time_y = h - 14 if show_date else middle(self.time_font, h)
        labels = []
        known = self.ctx.time_known()                       # (not set yet: --:-- and a dashed date)
        if s["show_time"]:
            label = hm(now, s["hours"], known=known)
            tight = s["time_y"] is None and h < 30   # a short panel: the digits must clear the top edge
            labels.append((thick(fitting(self.ctx.fonts, self.time_font, label, w, time_y if tight else None), not known), label,
                           s["time_align"], time_y, p["text"]))
        scrolling = None    # a date too long for the width, even in a smaller font: it scrolls (and is read through)
        if show_date:
            date = date_text(now, s["date_format"], known=known)
            date = date.upper() if s["uppercase_date"] else date
            auto = s["time_y"] is None and s["date_y"] is None and s["show_time"]   # (your own positions: your call)
            font, fits = date_font(self.ctx.fonts, self.date_font, date, w, date_y - time_y - 1 if auto else None)
            if fits:
                labels.append((thick(font, not known), date, s["date_align"], date_y, p["accent"]))
            else:
                scrolling = (font, date, date_y)
        placed = [(font, label, align_x(align, font.width(label), w), y, ink)
                  for font, label, align, y, ink in labels]
        if s["text_halo"] and (placed or scrolling):
            # Soft dark halo hugging the glyphs keeps text readable over bright wax.
            mask = Image.new("L", img.size)
            for font, label, x, y, _ in placed:
                font.draw(mask, x, y, label, 255)
            if scrolling:
                self.date_line(mask, *scrolling, 255, now)
            mask = mask.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(1))
            mask = mask.point(lambda v: int(v * s["text_halo"]))
            dark = Image.new("RGB", img.size, tuple(int(c) for c in p["bg_bottom"]))
            img = Image.composite(dark, img, mask)
        for font, label, x, y, ink in placed:
            font.draw(img, x, y, label, tuple(int(c) for c in ink))
        if scrolling:
            self.date_line(img, *scrolling, tuple(int(c) for c in p["accent"]), now)
        return img

    def date_line(self, img, font, date, baseline, ink, now):
        self.line(img, font, 1, baseline, self.ctx.width - 2, date, ink, now, key=("date", date))
