"""Seasonal garden: a cottage border through the year, with no gardener in sight.

Behind a picket fence, a bed of snowdrops and crocuses, daffodils, tulips, foxgloves, a rose, lavender, two
sunflowers and asters, each coming up, flowering and dying back in its own weeks (``year``); a holly behind the
end of the fence, red with berries in winter; a bird bath on the left and a spade left standing on the right (the
robin's perch). Its weather comes from the last cached OpenWeather reading (``seasonal.sky``): frost whitens the
tops, snow lies on them, the bird bath freezes in a hard frost, rain ripples it, tall plants sway in the wind, each
as one piece (frost and snow on them too). Visitors come and go (``wildlife``). The time sits either side of the
border, small in the top corners, or not at all.

Every picture is an Animator drawing (``resources/animator/garden_*.json``): ``garden_scene`` (layers Fence,
Evergreen, Bath, Water, Spade, Ground (soil and lawn) and Perch, hidden: the pixel the robin stands on) and
``garden_plants`` (a layer per plant, drawn at its best). Save your own over any of them and the clock uses it.
"""
from __future__ import annotations

import datetime as dt
import math

from PIL import Image

from bongo import sprites

from ..seasonal import sky, visits
from ..seasonal.scene import COMMON_CHOICES, COMMON_DEFAULTS, H, SNOW_LYING, W, SeasonalScene, lit, load_art
from ..seasonal.season import dim, mix, season_name, season_time, unit
from ..seasonal.visits import BUTTERFLIES
from . import wildlife, year

FROST, ICE = (210, 230, 255), (200, 226, 244)
BERRIES = (0.73, 0.98)      # season time: the holly's berries are red from late November to late February
LAWN = {"spring": (62, 142, 52), "summer": (54, 120, 44), "autumn": (80, 110, 50), "winter": (70, 92, 60)}
CRITTERS = ("tree_robin", *(f"tree_butterfly_{k}" for k in BUTTERFLIES), "garden_bee", "garden_blackbird",
            "garden_hedgehog", "garden_snail", "garden_glowworm")


def _pieces(cells: dict) -> list:
    """[(set of cells, top row)]: the separate plants of a layer (pixels touching each other), so a plant sways
    in the wind as one piece (never taking another layer's plant with it)."""
    left, out = set(cells), []
    while left:
        stack, piece = [left.pop()], set()
        while stack:
            x, y = stack.pop()
            piece.add((x, y))
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1), (x + 1, y + 1), (x - 1, y - 1), (x + 1, y - 1), (x - 1, y + 1)):
                if n in left:
                    left.remove(n)
                    stack.append(n)
        out.append((frozenset(piece), min(y for _, y in piece)))
    return out


class SeasonalGarden(SeasonalScene):
    """Seasonal garden: a cottage border through the year, with its weather and its visitors."""
    defaults = dict(COMMON_DEFAULTS)
    choices = dict(COMMON_CHOICES)
    basic = ("hemisphere", "show_time", "time_place", "weather", "wildlife")
    bottom_short = True             # on a short panel the bed, the lawn and who comes to them are what show
    band = (21, 27)                 # butterflies keep 2 px below the time either side
    # show_off: "robin", "bees", "blackbird", "hedgehog", "snail", "glowworms" or "butterfly:<kind>:<flight>"

    def setup(self):
        scene = sprites.load("garden_scene")
        fixed = {}
        for name in ("Fence", "Bath", "Spade"):
            fixed.update(lit(scene.layer(name)))
        self.fixed = fixed or lit(scene.frame(0))
        self.holly = lit(scene.layer("Evergreen"))
        leaf = [c for c in self.holly.values() if c[1] >= c[0]]
        self.holly_leaf = sorted(leaf)[len(leaf) // 2] if leaf else (42, 106, 56)
        ground = lit(scene.layer("Ground"))
        self.lawn = {p: c for p, c in ground.items() if c[1] > c[0]}
        self.soil = {p: c for p, c in ground.items() if p not in self.lawn}
        self.water = lit(scene.layer("Water"))
        perch = lit(scene.layer("Perch"))
        self.perch = min(perch) if perch else (48, 12)
        plants = sprites.load("garden_plants")
        self.border = year.prepare({name: lit(plants.layer(name)) for name in year.PLANTS})
        xs = [x for x, _ in self.fixed] + [x for x, _ in self.holly] + [p.x for ps in self.border.values() for p in ps] or [24, 40]
        self.left, self.right = min(xs), max(xs)
        self.critters = load_art(CRITTERS)
        self.setup_common()
        self._day = None

    # -- the border for one day: worked out once a day ----------------------------------------------------
    def day(self, today: dt.date, f: float) -> dict:
        key = (today, f)
        if self._day and self._day[0] == key:
            return self._day[1]
        berries = BERRIES[0] <= f < BERRIES[1]
        holly = {p: c if berries or c[1] >= c[0] else self.holly_leaf for p, c in self.holly.items()}
        layers, flowers = [], []
        for name, pixels in self.border.items():                 # back to front, as the layers are drawn
            here = {}
            for p in pixels:
                c = year.colour(name, p, f)
                if c is not None:
                    here[(p.x, p.y)] = c
                    if p.part == "flower" and c == p.colour:
                        flowers.append((p.x, p.y))
            pieces = [(cells, top) for cells, top in _pieces(here) if top < 22]   # only the tall ones sway
            swaying = frozenset().union(*(cells for cells, _ in pieces))
            layers.append(({p: c for p, c in here.items() if p not in swaying},
                           [({p: here[p] for p in cells}, top) for cells, top in pieces]))
        out = {"layers": layers, "holly": holly, "flowers": flowers, "season": season_name(f)}
        self._day = (key, out)
        return out

    def border_now(self, d, w, t) -> dict:
        """{(x, y): colour} of the plants as drawn now, layer by layer: each tall plant leaning in the wind as one
        piece, more towards its top (its head as one), slowly (about 2.6 s in a gale)."""
        gust = (0.5 + 0.5 * math.sin(t * (1.6 + 0.4 * w.wind))) * w.wind if w.wind else 0.0
        out = {}
        for still, pieces in d["layers"]:
            out.update(still)
            for cells, top in pieces:
                for (x, y), c in cells.items():
                    lean = max(0.0, min(1.0, (year.BASE - y) / max(1, year.BASE - top) / 0.7)) ** 1.5
                    out[(x + round(gust * lean), y)] = c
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
        season = d["season"]
        wet = (lambda c: dim(c, 0.86)) if w.wet else (lambda c: c)
        for (x, y), c in self.lawn.items():
            px[x, y] = SNOW_LYING if w.kind == "snow" else mix(c, LAWN[season], 0.6)
        for (x, y), c in self.soil.items():
            px[x, y] = dim(c, 0.82) if w.wet else c
        for (x, y), c in {**self.fixed, **d["holly"]}.items():
            px[x, y] = wet(c)
        self.bath(px, w, t)
        plants = self.border_now(d, w, t)
        for (x, y), c in plants.items():
            if 0 <= x < W:
                px[x, y] = wet(c)
        if w.frost or w.kind == "snow":                           # on whatever is on top now (a leaning plant's too)
            tops = {}
            for (x, y) in [*self.fixed, *d["holly"], *(p for p in plants if 0 <= p[0] < W)]:
                if y < tops.get(x, 99):
                    tops[x] = y
            if w.frost:
                self.frost_on(px, tops, FROST, 1.0, skip=self.water)   # the bath's water is ice instead
            if w.kind == "snow":
                self.snow_on(px, tops)
        here = self.visits(now, season, f, night, dusky, w, bool(d["flowers"]))
        for v in here:                                            # on the ground: dimmed with the garden at night
            if v.who == "robin":
                self.robin(scene, v, t, self.critters["tree_robin"])
            elif v.who in ("blackbird", "hedgehog", "snail"):
                self.visitor(scene, v, now, t, d)
        scene, _ = self.darken(scene, night, w)
        scene = self.flash(scene, w, t)
        for v in here:                                            # in the air, or giving light
            if v.who in ("butterfly", "bees", "glowworms"):
                self.visitor(scene, v, now, t, d)
        return self.finish(scene, now, w, t)

    def bath(self, px, w, t) -> None:
        """The water in the bird bath: ice in a hard frost, snow on it, rings when it rains."""
        for i, ((x, y), c) in enumerate(sorted(self.water.items())):
            if w.kind == "snow":
                px[x, y] = SNOW_LYING
            elif w.frost:
                px[x, y] = ICE
            elif w.wet and int(t * 4 + unit("ring", i) * 7) % 5 == 0:
                px[x, y] = (200, 224, 255)                          # a drop lands
            else:
                px[x, y] = c

    SHOW_LENGTH = {"bees": 28, "blackbird": 26, "hedgehog": 50, "snail": 40}   # seconds: a shown-off visit loops

    def shown_off(self) -> list | None:
        shown = super().shown_off()
        if shown and shown[0].who in self.SHOW_LENGTH:
            return [visits.Visit(shown[0].who, 0, self.SHOW_LENGTH[shown[0].who])]
        return shown

    def visitors(self, now, season, f, night, dusky, w, flowering) -> list:
        return wildlife.visitors(now, season, f, night, dusky, w, flowering)

    def visitor(self, scene, visit, now, t, d) -> None:
        k = self.visit_progress(visit, now, t)
        if k is None:
            return
        art = self.critters
        def put(name, x, y, picture, flip=False):
            if a := art.get(name):
                fr = a.frame(picture)
                if flip:
                    fr = fr.transpose(Image.FLIP_LEFT_RIGHT)
                scene.paste(fr, (int(x), int(y)), fr)
        if visit.who == "butterfly":
            self.butterflies(scene, visit, k, t, {kind: art.get(f"tree_butterfly_{kind}") for kind in visit.kinds})
        elif visit.who == "bees":
            for x, y, pic in wildlife.bees(k, t, visit.seed, d["flowers"] or [(30, 24), (36, 22)]):
                put("garden_bee", x, y, pic)
        elif visit.who == "blackbird":
            put("garden_blackbird", *wildlife.blackbird(k, visit.flip), visit.flip)
        elif visit.who == "hedgehog":
            put("garden_hedgehog", *wildlife.hedgehog(k, visit.flip), visit.flip)
        elif visit.who == "snail":
            put("garden_snail", *wildlife.snail(k, visit.flip, visit.seed), visit.flip)
        elif visit.who == "glowworms" and (a := art.get("garden_glowworm")):
            self.glow(scene, a, wildlife.glowworm_spots(visit.seed), t)
