"""Seasonal tree: an apple tree or an oak in the middle of the panel, through the year.

It comes into leaf, blossoms, fruits, turns and drops its leaves day by day (``year``), takes its weather from
the last cached OpenWeather reading (``sky``), and has visitors (``wildlife``): a robin on its branch,
butterflies on warm days (five kinds, alone, in chasing pairs, settling on a flower, or dancing in a little
group), fireflies on summer nights. The time sits either side of
the tree, small in the top corners, or not at all.

Every picture is a drawing in the Animator (``resources/animator/tree_*.json``). A tree's drawing has layers the
code reads by name: Wood, Leaves (in up to four greens, light to shade: summer), Blossom, Fruit, and Perch
(hidden: the one pixel of branch the robin stands on). Save your own over any of them and the clock uses it.
"""
from __future__ import annotations

import datetime as dt
import math

from PIL import Image

from bongo import sprites

from ..seasonal import sky
from ..seasonal.scene import COMMON_CHOICES, COMMON_DEFAULTS, H, SNOW_LYING, W, SeasonalScene, lit as _lit, load_art
from ..seasonal.visits import BUTTERFLIES
from . import wildlife, year

GROUND_Y = 31
GROUND = {"spring": (40, 112, 46), "summer": (36, 98, 40), "autumn": (86, 72, 36), "winter": (72, 60, 44)}
FROST = (170, 196, 232)
FLOWERS = ((246, 214, 70), (240, 236, 226), (186, 140, 240))


class SeasonalTree(SeasonalScene):
    """Seasonal tree: an apple tree or an oak through the year, with its weather and its visitors."""
    defaults = {"tree": "apple", **COMMON_DEFAULTS}
    choices = {"tree": list(year.TREES), **COMMON_CHOICES}
    basic = ("tree", "hemisphere", "show_time", "time_place", "weather", "wildlife")
    # show_off (SeasonalScene): "robin", "fireflies", or "butterfly:<kind>:<flight>"

    def setup(self):
        s = self.settings
        self.kind = s["tree"] if s["tree"] in year.SPECIES else "apple"
        art = sprites.load(f"tree_{self.kind}")
        self.wood = _lit(art.layer("Wood")) or _lit(art.frame(0))
        perch = _lit(art.layer("Perch"))
        self.perch = min(perch) if perch else (21, 13)
        self.tree = year.prepare(self.kind, _lit(art.layer("Leaves")), _lit(art.layer("Blossom")), _lit(art.layer("Fruit")))
        xs = [x for x, _ in self.wood] + [l.x for l in self.tree.leaves] or [24, 40]
        self.left, self.right = min(xs), max(xs)
        self.critters = {k[5:]: v for k, v in load_art(f"tree_{who}" for who in ("robin", "firefly", *(f"butterfly_{k}" for k in BUTTERFLIES))).items()}
        self.setup_common()
        self._day = None

    # -- the tree for one day: worked out once a day (and again when the snow starts or stops) --------
    def day(self, today: dt.date, f: float, season: str, snowing: bool):
        key = (today, snowing)
        if self._day and self._day[0] == key:
            return self._day[1]
        tree, sp = self.tree, year.SPECIES[self.kind]
        leaves = [(l, year.leaf_colour(tree, l, f)) for l in tree.leaves]
        shown = {(l.x, l.y): c for l, c in leaves if c}
        flowers = {(b[0], b[1]): c for b in tree.blossom if (c := year.blossom_colour(b, f))}
        apples = {(a[0], a[1]): c for a in tree.fruit if (c := year.fruit_colour(tree, a, f))}
        front = {**shown, **flowers, **apples}
        stirs = [p for p in front if p in shown and abs(p[0] - 31.5) > 9 and year.unit("stir", *p) < 0.35]
        tops = {}
        for (x, y) in list(front) + list(self.wood):
            if y < tops.get(x, 99):
                tops[x] = y
        fallen = sum(1 for l, c in leaves if c is None and f >= l.falls) / max(1, len(leaves))
        since = (f - sp.falls[1]) % 1.0                      # the litter rots down over the six weeks after the last leaf falls
        if f < sp.turns[0] or since < 0.5:
            fallen *= 0.0 if f < sp.turns[0] else max(0.0, 1 - since / 0.12) if f >= sp.falls[1] else 1.0
        out = {"front": front, "stirs": stirs, "tops": tops, "fallen": fallen, "season": season, "f": f,
               "falling": [(l.x, l.y, sp.autumn[l.last][l.tone - 1]) for l, c in leaves if c and f >= (l.turns + l.falls) / 2], "litter_colour": [sp.autumn[k][1] for k in range(4)],
               "petals": [(b[0], b[1], b[2]) for b in tree.blossom if b[4] - 0.02 <= f < b[4] + 0.03]}
        self._day = (key, out)
        return out

    # -- drawing ---------------------------------------------------------------------------------------
    def render(self, now):
        s = self.settings
        f = year.season_time(now.date(), self.hemisphere())
        season = year.season_name(f)
        w = sky.now(self.ctx.home) if s["weather"] else sky.CALM
        night, dusky = self.light(now)
        t = now.timestamp() % 86400
        d = self.day(now.date(), f, season, w.kind == "snow")
        scene = Image.new("RGB", (W, H))
        px = scene.load()
        self.ground(px, d, w)
        for (x, y), c in self.wood.items():
            px[x, y] = c
        here = self.visits(now, season, f, night, dusky, w)
        robin = next((v for v in here if v.who == "robin"), None)
        if robin:
            self.robin(scene, robin, t, self.critters["robin"])
        gust = w.wind and math.sin(t * (3 + w.wind)) > 0.3
        for (x, y), c in d["front"].items():
            if gust and (x, y) in d["stirs"]:
                continue
            px[x, y] = year.dim(c, 0.86) if w.wet else c
        if gust:
            for (x, y) in d["stirs"]:
                nx = x + (1 if x > 31 else -1)
                if 0 <= nx < W:
                    px[nx, y] = d["front"][(x, y)]
        if w.frost:
            self.frost_on(px, d["tops"], FROST, 0.5)
        if w.kind == "snow":
            self.snow_on(px, d["tops"])
        self.falling(px, d, t, w)
        scene, _ = self.darken(scene, night, w)
        scene = self.flash(scene, w, t)                       # lightning catches the tree: the sky stays black
        for v in here:
            if v.who != "robin":
                self.visitor(scene, v, now, t, night)
        return self.finish(scene, now, w, t)

    def ground(self, px, d, w) -> None:
        """A strip of ground under the tree, fading out before it reaches the time: grass, fallen leaves, snow."""
        season, f = d["season"], d["f"]
        for x in range(10, 54):
            edge = min(1.0, (min(x - 10, 53 - x) + 1) / 6)
            c = SNOW_LYING if w.kind == "snow" else GROUND[season]
            px[x, GROUND_Y] = year.dim(c, (0.7 if w.kind == "snow" else 1.15) * edge * (0.8 + 0.2 * year.unit("ground", x)))
            near = 1 - abs(x - 31.5) / 24
            if w.kind == "snow":
                continue
            if year.unit("litter", x) < d["fallen"] * 1.4 * near:
                px[x, GROUND_Y - 1] = year.dim(d["litter_colour"][int(year.unit("leaf", x) * 4)], 0.8)
            elif 0.03 < f < 0.22 and abs(x - 31.5) > 5 and year.unit("flower", x) < 0.12:
                px[x, GROUND_Y - 1] = FLOWERS[int(year.unit("which", x) * 3)]
            elif 0.02 < f < 0.55 and abs(x - 31.5) > 3 and year.unit("tuft", x) < 0.3 * edge:
                px[x, GROUND_Y - 1] = year.dim(GROUND[season], 1.5)

    def falling(self, px, d, t, w) -> None:
        """Leaves on their way down in autumn (more in the wind), petals at the end of the blossom."""
        def drift(items, count, speed=1.25):
            for i in range(count):
                period = 2.6 + 2 * year.unit("fall", i, 0)
                k, turn = math.modf(t / period + year.unit("fall", i, 1))
                x0, y0, c = items[int(year.unit("which", int(turn), i) * len(items))]
                y = y0 + (GROUND_Y - 1 - y0) * min(1.0, k * speed)
                x = round(x0 + math.sin(k * 9 + i) * 1.5 + w.wind * k * 9)
                if y < GROUND_Y - 1 and 0 <= x < W:
                    px[x, round(y)] = c
        if d["falling"]:
            drift(d["falling"], min(6, 1 + len(d["falling"]) // 60 + 2 * w.wind))
        if d["petals"]:
            drift(d["petals"], 3, 1.1)

    def visitors(self, now, season, f, night, dusky, w) -> list:
        return wildlife.visitors(now, season, f, night, dusky, w)

    def visitor(self, scene, visit, now, t, night) -> None:
        k = self.visit_progress(visit, now, t)
        if k is None:
            return
        if visit.who == "butterfly":
            self.butterflies(scene, visit, k, t, {kind: self.critters.get(f"butterfly_{kind}") for kind in visit.kinds})
        elif visit.who == "fireflies" and (art := self.critters["firefly"]):
            self.glow(scene, art, wildlife.firefly_spots(t), t)
