"""Seasonal lake: a still lake between two clumps of reeds, with its ducks, through the year.

The reeds come up green in spring, stand tall all summer with their bulrush heads, turn to straw in autumn and
stand broken and pale through the winter; water lilies spread their pads in late spring and flower in summer;
fallen leaves drift across in autumn. Its weather comes from the last cached OpenWeather reading
(``seasonal.sky``): rain rings the water, the edges ice over in a hard frost, snow lies on the banks, the reeds
sway in the wind, and on a still autumn or winter morning a mist lies on the water. Visitors come and go
(``wildlife``): mallards, ducklings in spring, a heron now and then, dragonflies, bats, a jumping fish. The time
sits either side of the lake, small in the top corners, or not at all.

Every picture is an Animator drawing (``resources/animator/lake_*.json`` and the shared ``seasonal_bat``):
``lake_scene`` has the layers Water, Bank, Reeds (green stems drawn light to shade; the brown bulrush heads) and
Lilies (pads and flowers). Save your own over any of them and the clock uses it: where the birds swim, where the
heron stands and where rain stops all follow the water you draw. A drawing saved without those layers is shown
whole, as the bank.
"""
from __future__ import annotations

import datetime as dt
import math
from types import SimpleNamespace

from PIL import Image

from bongo import sprites

from ..seasonal import sky
from ..seasonal import visits
from ..seasonal.scene import COMMON_CHOICES, COMMON_DEFAULTS, H, W, SeasonalScene, lit, load_art
from ..seasonal.season import mix, season_name, season_time, tones, unit
from . import wildlife

FROST, ICE = (210, 230, 255), (176, 206, 232)
SHINE, RING, MIST, SPRAY = (120, 170, 220), (170, 210, 245), (150, 158, 172), (220, 236, 255)
STRAW = ((214, 188, 120), (180, 152, 92), (140, 116, 70))        # the reeds in autumn, light to shade
WINTER = ((200, 186, 150), (168, 152, 118), (128, 114, 88))       # bleached through the winter
FRESH = ((150, 220, 90), (110, 190, 70), (80, 150, 52))            # new shoots in spring
FLUFF = (220, 206, 176)                                            # a bulrush head bursting in winter
LEAVES = ((226, 140, 40), (200, 90, 40), (230, 190, 60))
CRITTERS = ("lake_drake", "lake_hen", "lake_duckling", "lake_heron", "lake_dragonfly", "seasonal_bat")
BASE = 26                                                          # where the reeds stand in the water


def _pieces(cells) -> list:
    """[(set of cells, top row)]: the separate stems of the reeds (touching pixels), each to sway as one piece."""
    left, out = set(cells), []
    while left:
        stack, piece = [left.pop()], set()
        while stack:
            x, y = stack.pop()
            piece.add((x, y))
            for n in ((x, y + 1), (x, y - 1), (x + 1, y - 1), (x - 1, y - 1), (x + 1, y + 1), (x - 1, y + 1)):
                if n in left:                              # up, down and diagonal: a leaf joins its stem,
                    left.remove(n)                         # two stems side by side stay apart
                    stack.append(n)
        out.append((frozenset(piece), min(y for _, y in piece)))
    return out


class SeasonalLake(SeasonalScene):
    """Seasonal lake: reeds, lilies and ducks through the year, with the weather and the visitors."""
    defaults = dict(COMMON_DEFAULTS)
    choices = dict(COMMON_CHOICES)
    basic = ("hemisphere", "show_time", "time_place", "weather", "wildlife")
    bottom_short = True             # on a short panel the water, and who is on it, are what show
    # show_off: "ducks", "brood", "heron", "dragonfly" or "bats" (each drawing's visitor, for "See it where it's used")
    SHOW_LENGTH = {"ducks": 30, "brood": 30, "heron": 40, "dragonfly": 14, "bats": 20}

    def setup(self):
        art = sprites.load("lake_scene")
        self.water, self.bank = lit(art.layer("Water")), lit(art.layer("Bank"))
        reeds, lilies = lit(art.layer("Reeds")), lit(art.layer("Lilies"))
        if not (self.water or self.bank or reeds or lilies):        # saved as one layer: all of it is the bank
            self.bank = lit(art.frame(0))
        self.heads = {p: c for p, c in reeds.items() if c[0] > c[1]}
        stems = {p: c for p, c in reeds.items() if p not in self.heads}
        tone = tones(stems.values())
        self.stems = {p: (c, min(2, tone[c] - 1)) for p, c in stems.items()}   # light, mid, shade
        self.pieces = _pieces(reeds)
        self.head_columns = {x for x, _ in self.heads}
        self.pads = {p: c for p, c in lilies.items() if c[1] > c[0] and c[1] > c[2]}
        self.flowers = {p: c for p, c in lilies.items() if p not in self.pads}
        self.rows = {}
        for x, y in self.water:
            a, b = self.rows.get(y, (x, x))
            self.rows[y] = (min(a, x), max(b, x))
        wxs = [x for x, _ in self.water] or [15, 49]                # where the water is (the built-in lake's if none)
        self.swim = (min(wxs), max(wxs))                            # a swimming bird is only ever seen over the water
        self.water_top = min(self.rows, default=23)
        rows = sorted(self.rows) or [23, 30]
        body = rows[1:-2] or rows                                   # the shine: four rows inside the water
        self.shine_rows = sorted({body[round(i * (len(body) - 1) / 3)] for i in range(4)})
        middle = (self.swim[0] + self.swim[1]) // 2
        self.heron_spots, self.heron_top = (middle + 1, middle - 10), self.water_top - 5
        xs = wxs + [x for x, _ in reeds]
        self.left, self.right = min(xs), max(xs)
        self.critters = load_art(CRITTERS)
        self.guard = lambda x, y: False                             # where visitors keep off (the time): set per frame
        self.setup_common()
        self._day = None

    def dry(self, x, y) -> bool:
        """Where rain and snow stop (scene rows and columns): on the water and all the way down below it (on a tall
        panel there is black under the lake), so drops make rings instead."""
        return self.swim[0] <= x <= self.swim[1] and y >= self.water_top

    # -- the lake for one day ----------------------------------------------------------------------------
    def day(self, today: dt.date, f: float) -> dict:
        if self._day and self._day[0] == (today, f):
            return self._day[1]
        top = min((y for _, y in self.stems), default=12)
        reeds = {}
        for (x, y), (c, t) in self.stems.items():
            rise = (BASE - y) / max(1, BASE - top)
            u = unit("reed", x, y)
            if f < 0.2:                                        # spring: new shoots rise through last year's stubble
                grow = 0.8 * f / 0.2 + 0.05 * u                # (each stem in its own days)
                if rise <= grow:
                    reeds[(x, y)] = mix(FRESH[t], c, f / 0.2)
                elif rise <= 0.45:
                    reeds[(x, y)] = WINTER[t]
            elif f < 0.5:
                reeds[(x, y)] = c
            elif f < 0.75:                                     # autumn: each stem turns in its own days
                k = min(1.0, max(0.0, (f - 0.5 - 0.1 * u) / 0.12))
                reeds[(x, y)] = mix(c, STRAW[t], k)
            else:                                              # winter: bleached, the tops broken off (not a bulrush's),
                cut = max(0.0, (f - 0.96) / 0.04)              # cut down to stubble over the last two weeks of February
                keep = 0.75 - 0.3 * cut
                tall = 1.0 - 0.55 * cut                         # the head stems and a few others come down gradually too
                if rise < keep or (rise < tall and (u < 0.3 or x in self.head_columns)):
                    reeds[(x, y)] = mix(STRAW[t], WINTER[t], min(1.0, (f - 0.75) / 0.05))
        for (x, y), c in sorted(self.heads.items(), key=lambda kv: -kv[0][1]):
            if not ((x, y + 1) in reeds and ((x, y + 1) not in self.heads or (x, y + 2) in reeds)):
                continue                                       # no stem under it: no head
            if 0.28 <= f < 0.80:
                reeds[(x, y)] = c
            elif f >= 0.80 or f < 0.04:
                reeds[(x, y)] = mix(c, FLUFF, 0.7) if unit("fluff", x, y) < 0.6 else c
        lilies = {}
        if 0.12 <= f < 0.66:
            for p, c in self.pads.items():
                if (f - 0.12) / 0.08 >= unit("pad", *p) * 0.8:
                    lilies[p] = mix(c, (170, 150, 60), max(0.0, (f - 0.58) / 0.08))
            for p, c in self.flowers.items():
                if 0.28 <= f < 0.48:
                    lilies[p] = c
                elif 0.22 <= f < 0.28:
                    lilies[p] = (120, 160, 80)                 # a bud
        out = {"reeds": reeds, "lilies": lilies, "season": season_name(f), "f": f,
               "pieces": [(cells & reeds.keys(), t) for cells, t in self.pieces]}
        self._day = ((today, f), out)
        return out

    # -- drawing ---------------------------------------------------------------------------------------
    def render(self, now):
        s = self.settings
        f = season_time(now.date(), self.hemisphere())
        w = sky.now(self.ctx.home) if s["weather"] else sky.CALM
        night, dusky = self.light(now)
        t = now.timestamp() % 86400
        d = self.day(now.date(), f)
        scene = Image.new("RGB", (W, H))
        px = scene.load()
        self.lake(px, d, w, t, now, dusky)
        for (x, y), c in d["lilies"].items():
            px[x, y] = c
        here = self.visits(now, f, w)
        ox, oy = self.origin(self.ctx.width, self.ctx.height)
        top = -oy                                                     # flying birds come down from the panel's top
        boxes = self.time_boxes(SimpleNamespace(width=self.ctx.width), ox, oy, now) if s["show_time"] else []
        clear = self.keep_out(boxes)                                  # on a small panel the time is over the water:
        self.guard = lambda x, y: clear(x + ox, y + oy)               # visitors keep 2 px off it there too
        flyers = []
        for v in here:
            if v.who in ("ducks", "sleeper", "fish", "heron"):
                flyers += self.visitor(scene, px, v, now, t, top)
        self.reeds(px, d, w, t)
        for (x, y), c in self.bank.items():
            px[x, y] = c
        if w.kind == "snow":
            self.snow_on(px, {x: y for x, y in sorted(self.bank, key=lambda p: -p[1])}, cover=0.9)
        for v in here:
            if v.who in ("dragonfly", "bats"):
                self.visitor(scene, px, v, now, t, top)
        scene, gain = self.darken(scene, night, w)
        scene = self.flash(scene, w, t)

        def flying(img, ox, oy, clear):                              # on the whole panel, so they come from its top,
            for fr, x, y in flyers:                                   # never on the time or the 2 px round it
                if gain < 1:
                    fr = Image.merge("RGBA", (*(b.point(lambda v: int(v * gain)) for b in fr.split()[:3]), fr.split()[3]))
                self.paste_clear(img, fr, x + ox, y + oy, clear)
        return self.finish(scene, now, w, t, also_keep_out=self.dry, before_time=flying if flyers else None)

    def lake(self, px, d, w, t, now, dusky) -> None:
        """The water: its own colours, a slow shine moving over it, ice at the edges in a hard frost, rings when it
        rains, leaves drifting in autumn, mist on a still autumn or winter morning."""
        for (x, y), c in self.water.items():
            px[x, y] = c
        speed = 1.5 + 2.5 * w.wind
        for i, y in enumerate(self.shine_rows):                # the shine: short light streaks drifting across
            a, b = self.rows.get(y, self.swim)
            x0 = a + (unit("shine", i) * (b - a) + t * speed * (0.6 + 0.4 * unit("sp", i))) % (b - a + 8) - 4
            for j in range(3):
                x = round(x0) + j
                if (x, y) in self.water:
                    px[x, y] = mix(px[x, y], SHINE, 0.55 - 0.15 * abs(j - 1))
        if w.frost:                                            # a hard frost: ice in from the edges (council Q5)
            for y, (a, b) in self.rows.items():
                reach = min(4 + int(unit("ice", y) * 3), (b - a + 1) // 2)   # never more than half the row
                for x in list(range(a, a + reach)) + list(range(b - reach + 1, b + 1)):
                    if (x, y) in self.water:                   # only on water (a row may have gaps)
                        px[x, y] = ICE
        if w.wet:
            for i in range(6 if w.kind == "storm" else 4):     # rings where the drops land
                period = 1.1 + unit("drop", i)
                k, n = math.modf(t / period + unit("drop", i, 1))
                x = round(20 + unit("drop x", i, n) * 24)
                y = 24 + int(unit("drop y", i, n) * 6)
                self.ring(px, x, y, k * 3, 1 - k)
        if 0.55 <= d["f"] < 0.72:                              # autumn leaves drifting across
            for i in range(3):
                x = round((unit("leaf", i) * 40 + t * (0.25 + 0.15 * unit("lsp", i)) * (1 + w.wind)) % 40) + 14
                y = 25 + int(unit("leaf y", i) * 5)
                if (x, y) in self.water:
                    px[x, y] = LEAVES[i]
        if dusky and now.hour < 12 and w.day is not None and w.wind == 0 and d["season"] in ("autumn", "winter"):
            top = self.water_top                               # morning mist lying on the water, drifting slowly
            a, b = self.rows.get(top, self.swim)               # (only from a real, cached, still reading)
            for y, (x0, x1) in ((top - 1, (a + 2, b - 2)), (top, (a, b))):
                for x in range(x0, x1 + 1):
                    if unit("mist", x + int(t / 3), y) < (0.75 if y == top else 0.45):
                        px[x, y] = mix(px[x, y], MIST, 0.5)

    def ring(self, px, x, y, r: float, strength: float) -> None:
        """A ring spreading on the water, ``r`` px out: an oval (its far side a row up), fading as it goes."""
        r = round(r)
        points = [(x - r, y, 1.0), (x + r, y, 1.0)] if r else [(x, y, 1.0)]
        if r >= 2:
            points += [(x - r + 1, y - 1, 0.5), (x + r - 1, y - 1, 0.5), (x - r + 1, y + 1, 0.5), (x + r - 1, y + 1, 0.5)]
        for px_, py, k in points:
            if (px_, py) in self.water and not self.guard(px_, py):
                px[px_, py] = mix(px[px_, py], RING, max(0.0, strength) * k)

    def reeds(self, px, d, w, t) -> None:
        reeds = d["reeds"]
        if w.wind:                                             # each stem sways as one piece, more at the top
            gust = (0.5 + 0.5 * math.sin(t * (1.6 + 0.4 * w.wind))) * w.wind
            moved, swaying = {}, set()
            for cells, top in d["pieces"]:
                if not cells:
                    continue
                low = max(y for _, y in cells)
                for (x, y) in cells:
                    dx = round(gust * ((low - y) / max(1, low - top)) ** 1.5)
                    moved[(x + dx, y)] = reeds[(x, y)]
                swaying |= cells
            reeds = {**{p: c for p, c in reeds.items() if p not in swaying}, **moved}
        tops = {}                                              # each column's top as drawn now (leaning with its stem)
        for (x, y), c in reeds.items():
            if 0 <= x < W:
                px[x, y] = c
                if y < tops.get(x, H):
                    tops[x] = y
        if w.frost:
            self.frost_on(px, tops, FROST, 1.0)
        if w.kind == "snow":
            self.snow_on(px, tops, cover=0.7)

    def shown_off(self) -> list | None:
        shown = super().shown_off()
        if not shown:
            return shown
        who = shown[0].who
        if who in ("ducks", "brood"):
            kinds = ("hen", "drake") if who == "ducks" else ("hen", "duckling", "duckling", "duckling", "duckling")
            return [visits.Visit("ducks", 0, self.SHOW_LENGTH[who], kinds=kinds, flight="fly" if who == "ducks" else "brood")]
        if who in self.SHOW_LENGTH:
            return [visits.Visit(who, 0, self.SHOW_LENGTH[who])]
        return shown

    def visitors(self, now, f, w) -> list:
        return wildlife.visitors(now, f, lambda s: self.light_at(now, s), w)

    def visitor(self, scene, px, visit, now, t, top) -> list:
        """Draws ``visit`` on the scene; returns [(picture, x, y)] for the birds in the air, to go on the whole
        panel."""
        k = self.visit_progress(visit, now, t)
        if k is None:
            return []
        art, flyers = self.critters, []
        def picture(name, pic, flip=False):
            a = art.get("seasonal_bat" if name == "bat" else f"lake_{name}")
            if a is None:
                return None
            fr = a.frame(pic)
            return fr.transpose(Image.FLIP_LEFT_RIGHT) if flip else fr
        swim_ = self.swim
        def swim(fr, x, y, fade=1.0):                          # only the part over the water's width
            x, y = int(round(x)), int(round(y))
            if fade < 1:                                       # coming or going gently: the bird fades in or out
                fr = fr.copy()
                fr.putalpha(fr.getchannel("A").point(lambda v: int(v * fade)))
            a, b = max(0, swim_[0] - x), min(fr.width, swim_[1] + 1 - x)
            if a < b:
                self.paste_clear(scene, fr.crop((a, 0, b, fr.height)), x + a, y, self.guard)
        if visit.who in ("ducks", "sleeper"):
            birds = wildlife.ducks(visit, k, t, top - 6) if visit.who == "ducks" else [wildlife.sleeper(visit, t)]
            for kind, x, y, pic, facing, splash in birds:
                if (fr := picture(kind, pic, not facing)) is None:
                    continue
                w_, h_ = fr.size
                left = x - w_ / 2
                if pic >= 5:
                    flyers.append((fr, int(round(left)), int(round(y - h_ + 1))))
                    continue
                if pic in (2, 3) and kind != "duckling":       # dabbling: a ring spreads round it
                    self.ring(px, int(x), int(y), 4 + (t * 2) % 2, 0.7)
                fade = min(1.0, k * visit.length / 3, (1 - k) * visit.length / 3) if visit.who == "sleeper" else 1.0
                swim(fr, left, y - h_ + 1, fade)
                if splash:
                    for dx, dy in ((-2, 0), (w_ + 1, 0), (-1, -1), (w_, -1), (w_ // 2, -2)):
                        p = (int(left + dx), int(y + dy))
                        if swim_[0] <= p[0] <= swim_[1] and 0 <= p[1] < H and unit("spray", p, int(t * 8)) < 0.6 \
                                and not self.guard(*p):
                            px[p] = SPRAY
        elif visit.who == "heron":
            x, y, pic = wildlife.heron(visit, k, t, top - 12, self.heron_spots, self.heron_top)
            if (fr := picture("heron", pic, visit.flip)) is not None:
                if pic >= 2:
                    flyers.append((fr, int(round(x)), int(round(y))))
                else:
                    self.paste_clear(scene, fr, int(x), int(y), self.guard)
        elif visit.who == "fish":
            x, y, r = wildlife.fish_ring(visit, k)
            if r < 0.6 and not self.guard(int(x), int(y) - 1):
                px[int(x), int(y) - 1] = SPRAY                  # the splash
            self.ring(px, int(x), int(y), r, 1 - k * 0.8)
        elif visit.who == "dragonfly":
            x, y, pic = wildlife.dragonfly(visit, k, t)
            if (fr := picture("dragonfly", pic, visit.flip)) is not None:
                self.paste_clear(scene, fr, x - 2, y, self.guard)
        elif visit.who == "bats":
            for x, y, pic in wildlife.bats(visit, k, t):
                if (fr := picture("bat", pic)) is not None:
                    self.paste_clear(scene, fr, x - 2, y, self.guard)
        return flyers
