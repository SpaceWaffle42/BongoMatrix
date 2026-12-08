"""The garden's year: when each plant in the border comes up, grows, flowers, sets seed and dies back.

Every plant is a layer of the ``garden_plants`` drawing, drawn at its best (in flower, at full height). Each of
its pixels gets its own days from the plant's calendar and its place in the drawing (``unit``), so the border
moves on a little every day and looks the same all day: stems rise from the soil up, buds colour and open one by
one, petals go over, seed heads brown, and the plant is cut back. Times are season time (``seasonal.season``):
0 is the first day of spring, so the whole border follows the hemisphere.

A pixel's part in its plant comes from its colour: green is leaf and stem, a plant's ``keep`` colours stay all
year (rose canes, lavender's leaves), everything else is flower.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..seasonal.season import dim, mix, unit

BASE = 29                       # the soil line: plants grow up from here
STRAW, SEED, HIP = (150, 128, 72), (96, 70, 40), (200, 78, 36)
OVER = (120, 96, 70)            # a flower gone over


@dataclass(frozen=True)
class Plant:
    up: float                   # the first shoots
    full: float                 # full height
    bloom: tuple                # flowers open between these two (each its own day), then go over
    seed: float                 # flowers gone; leaves browning
    gone: float                 # cut back: nothing left (but its keep colours)
    keep: tuple = ()            # colours that stay all year
    hips: bool = False          # a rose: some flowers turn to hips until ``gone``
    leaves_fall: tuple = ()     # a shrub's leaves fall between these two (its stems stay)
    heads: tuple = ()           # flower colours that stay on as a seed head (sunflower centres)


# season time: 0 = 1 March in the north (1 September in the south); 0.25 June, 0.5 September, 0.75 December
PLANTS = {
    "Bulbs": Plant(up=0.86, full=0.92, bloom=(0.89, 0.04), seed=0.08, gone=0.13),
    "Daffodils": Plant(up=0.93, full=0.03, bloom=(0.05, 0.15), seed=0.20, gone=0.30),
    "Foxgloves": Plant(up=0.04, full=0.20, bloom=(0.21, 0.36), seed=0.45, gone=0.55),
    "Roses": Plant(up=0.07, full=0.15, bloom=(0.25, 0.52), seed=0.60, gone=0.85, keep=((106, 74, 46),), hips=True,
                   leaves_fall=(0.62, 0.74)),
    "Tulips": Plant(up=0.99, full=0.09, bloom=(0.13, 0.22), seed=0.25, gone=0.32),
    "Lavender": Plant(up=0.18, full=0.27, bloom=(0.30, 0.47), seed=0.52, gone=0.62,
                      keep=((78, 154, 90), (58, 122, 70), (42, 90, 52))),
    "Sunflowers": Plant(up=0.17, full=0.40, bloom=(0.38, 0.52), seed=0.56, gone=0.66,
                        heads=((138, 90, 44), (90, 52, 24))),
    "Asters": Plant(up=0.12, full=0.42, bloom=(0.48, 0.66), seed=0.72, gone=0.78),
}
HEADS = ("Bulbs", "Daffodils", "Tulips", "Sunflowers")   # big single flowers: each opens all at once
# within the Bulbs layer the snowdrops (white) come a little before the crocuses
EARLIER = {"Bulbs": ({(244, 244, 238), (200, 208, 200)}, -0.04)}


def since(f: float, start: float) -> float:
    """How far (season time) ``f`` is after ``start``, going round the year: 0 .. 1."""
    return (f - start) % 1.0


def green(c) -> bool:
    r, g, b = c[:3]
    return g > r and g >= b


@dataclass
class Pixel:
    x: int
    y: int
    colour: tuple
    part: str                    # "leaf", "flower", "head" or "keep"
    rise: float                  # 0 (at the soil) .. 1 (the top of the plant): when it shows as the plant grows
    opens: float = 0.0           # flowers: how far into the bloom window this one opens (0..1)
    lasts: float = 0.0           # flowers: how long it stays open, as a share of the window
    shift: float = 0.0           # its plant's calendar moved by this much (snowdrops before crocuses)
    hip: bool = False
    early: float = 0.0           # cut back this much before its plant's ``gone`` (top first, over a few weeks)


def prepare(layers: dict) -> dict:
    """{plant name: [Pixel]} for ``layers``: {plant name: {(x, y): colour}} from the drawing."""
    border = {}
    for name, px in layers.items():
        plant = PLANTS.get(name)
        if plant is None or not px:
            continue
        top = min(y for _, y in px)
        early = EARLIER.get(name)
        flowers = [(x, y) for (x, y), c in px.items() if not green(c) and c not in plant.keep]
        head = {}                                           # each flower (touching flower pixels) opens as one
        for p in sorted(flowers, key=lambda q: (q[1], q[0])):
            near = [head[n] for n in ((p[0] - 1, p[1]), (p[0], p[1] - 1), (p[0] - 1, p[1] - 1), (p[0] + 1, p[1] - 1)) if n in head]
            head[p] = min(near) if near else p
        tops = {}                                           # a head's highest pixel: the whole head shows and goes with it
        for p, a in head.items():
            tops[a] = min(tops.get(a, p[1]), p[1])
        out = []
        for (x, y), c in sorted(px.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            part = "keep" if c in plant.keep else "leaf" if green(c) else "head" if c in plant.heads else "flower"
            one = name in HEADS and (x, y) in head            # part of a big single flower: as one piece
            anchor = head[(x, y)] if one else (x, y)
            rise = (BASE - 1 - (tops[anchor] if one else y)) / max(1, BASE - 1 - top)
            shift = 0.0
            if early:                                       # which plant of the layer is this pixel's (its nearest flower)
                near = min(flowers, key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2) if flowers else (x, y)
                if px.get(near) in early[0]:
                    shift = early[1]
            u = [unit("garden", name, *anchor, k) for k in range(3)]
            if name == "Foxgloves":                         # a spike opens from the bottom bell up
                opens, lasts = min(0.85, 0.15 * u[0] + 0.55 * (1 - rise)), 0.35 + 0.4 * u[2]
            elif name in HEADS:
                opens, lasts = 0.1 * u[0] + 0.3 * u[1], 0.6 + 0.3 * u[2]
            else:                                           # a bush or a clump: its flowers open over the weeks
                opens, lasts = min(0.85, 0.15 * u[0] + 0.55 * u[1]), 0.35 + 0.4 * u[2]
            out.append(Pixel(x, y, c[:3], part, rise, opens, lasts, shift, plant.hips and u[2] < 0.45,
                             0.05 * rise + 0.01 * unit("garden", name, *anchor, "cut")))   # cut back from the top down
        border[name] = out
    return border


def colour(name: str, p: Pixel, f: float):
    """This pixel's colour at season time ``f``, or None: not there now."""
    plant = PLANTS[name]
    if p.part == "keep":
        return p.colour
    f = (f - p.shift) % 1.0
    life = since(plant.gone, plant.up) - p.early            # from the first shoot to cut back (this pixel)
    age = since(f, plant.up)
    if age >= life:
        return None
    grow = min(1.0, age / max(0.001, since(plant.full, plant.up)))
    if p.rise > grow + 1e-9:
        return None
    if plant.leaves_fall and p.part == "leaf":              # a shrub: leaves fall in autumn, stems stay
        a, b = plant.leaves_fall
        if since(f, plant.up) >= since(b, plant.up):
            return None
        if since(f, plant.up) >= since(a, plant.up):
            k = since(f, a) / max(0.001, since(b, a))
            return mix(p.colour, (196, 150, 60), k) if unit("fall", p.x, p.y) > k else None
    seed_at, bloom_a, bloom_b = since(plant.seed, plant.up), since(plant.bloom[0], plant.up), since(plant.bloom[1], plant.up)
    if p.part == "leaf":
        fresh = age / max(0.001, since(plant.full, plant.up))
        c = mix((180, 232, 106), p.colour, min(1.0, fresh * 1.6 + 0.2))      # bright new growth, deepening
        if age >= seed_at:                                  # going over: leaves brown towards straw
            k = (age - seed_at) / max(0.001, life - seed_at)
            c = mix(p.colour, STRAW, min(1.0, k * 1.5 + 0.15))
        return c
    window = max(0.001, bloom_b - bloom_a)
    opens = bloom_a + p.opens * window
    closes = min(bloom_b + 0.02, opens + p.lasts * window)
    if p.part == "head":                                    # a sunflower's centre: green bud, then the head, then seed
        if age < opens:
            return (92, 160, 58)
        return p.colour if age < seed_at else mix(p.colour, SEED, 0.7)
    if age < opens:                                         # a bud: green, colouring just before it opens
        return mix((92, 160, 58), p.colour, 0.35) if age > opens - 0.02 else (92, 160, 58)
    if age < closes:
        return p.colour
    if p.hip and age < life:
        return HIP
    if age < seed_at:                                       # gone over: faded, browning
        return mix(dim(p.colour, 0.8), OVER, min(1.0, (age - closes) / 0.04))
    return None
