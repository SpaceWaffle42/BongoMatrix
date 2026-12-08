"""Who comes to the lake, and when (none of them always there): mallards flying in, swimming, dabbling and flying
off again, a pair or one on its own, by day; in spring a duck with her ducklings swimming out of the reeds; a duck
asleep on the water now and then at night; a grey heron, rarely, standing in the shallows for a while and striking
once; dragonflies on warm, still summer days; bats over the water on summer evenings; and a fish jumping now and
then (a ring on the water). Worked out from the date and the time, so a restart (or another Matrix) shows the same
ones."""
from __future__ import annotations

import datetime as dt
import math

from ..seasonal.season import unit
from ..seasonal.visits import Visit, slot

LEFT, RIGHT = 26, 38            # open water the ducks keep to (x of a duck's middle): clear of the reeds
BROOD = (0.12, 0.30)            # season time: the weeks a duck has ducklings with her


DUCKS = ("ducks", 300, 0.35, (120, 240), (5, 60))   # every (s), chance, how long (s), when in its slot (s)
SLEEPER = ("sleeper", 900, 0.5, (300, 700), (10, 200))
HERON = ("heron", 900, 0.25, (60, 120), (10, 700))


def visitors(now: dt.datetime, f: float, light, weather) -> list:
    """The visits going on at ``now`` (each kind at most once). ``light(s)``: (night, dusk or dawn) at ``s`` seconds
    after midnight. Whether a visit comes goes by the light at its own start, so one under way at sunset or sunrise
    runs on to its end (never cut off in view, never starting part-way)."""
    day, s = now.date(), now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
    out = []
    still = not weather.wet and weather.kind not in ("snow", "fog") and weather.wind == 0
    def add(v, when):
        if v and when(*light(v.start)):
            out.append(v)
    if weather.kind != "storm":
        add(slot(DUCKS[0], day, s, *DUCKS[1:], party(f)), lambda night, dusky: not night)
        for v, when in ((slot(SLEEPER[0], day, s, *SLEEPER[1:]), lambda night, dusky: night),
                        (slot(HERON[0], day, s, *HERON[1:]), lambda night, dusky: not night and not dusky)):
            if v and not _ducks_during(day, v, f, light):       # never while ducks are on the water
                add(v, when)
    if still and 0.25 <= f <= 0.50:
        add(slot("dragonfly", day, s, 150, 0.5, (10, 20), (5, 120)), lambda night, dusky: not night and not dusky)
    if not weather.wet and 0.12 <= f <= 0.65:
        add(slot("bats", day, s, 200, 0.6, (15, 30), (5, 160)), lambda night, dusky: dusky and now.hour >= 12)
    if not weather.wet and 0.12 <= f <= 0.70:
        add(slot("fish", day, s, 90, 0.3, (3, 3), (5, 80)), lambda night, dusky: not night)
    return out


def _ducks_during(day: dt.date, visit: Visit, f: float, light) -> bool:
    """Whether a duck visit is on the water at any moment of ``visit``."""
    who, every = DUCKS[0], DUCKS[1]
    end = visit.start + visit.length
    for k in range(int(visit.start // every) - 1, int(end // every) + 1):
        v = slot(who, day, k * every + DUCKS[4][1] + 1, *DUCKS[1:], party(f))   # the slot's own visit, if it has one
        if v and v.start < end and visit.start < v.start + v.length and not light(v.start)[0]:
            return True
    return False


def party(f: float):
    """Who a duck visit is: a pair, a drake or a duck on their own, or (in its weeks) a duck and her ducklings."""
    def make(day, n):
        if BROOD[0] <= f < BROOD[1] and unit("brood", day, n) < 0.45:
            return {"kinds": ("hen",) + ("duckling",) * (3 + int(unit("how many", day, n) * 3)), "flight": "brood"}
        r = unit("party", day, n)
        return {"kinds": ("hen", "drake") if r < 0.6 else ("drake",) if r < 0.8 else ("hen",), "flight": "fly"}
    return make


def _swim(k: float, seed: int) -> tuple:
    """(x, y) of a swimming duck at ``k`` (0..1 of its time on the water): a slow wander about the open water."""
    ph = [unit("swim", seed, j) * 6.3 for j in range(2)]
    x = (LEFT + RIGHT) / 2 + (RIGHT - LEFT) / 2 * math.sin(2 * math.pi * k * 1.3 + ph[0])
    y = 27 + 1.6 * math.sin(2 * math.pi * k * 0.9 + ph[1])
    return x, y


def _dabbling(k: float, seed: int, n: int) -> int | None:
    """The dabbling picture (2 head down, 3 tail up) if this duck is feeding at ``k``, else None."""
    for j in range(3):
        at = 0.2 + 0.25 * j + 0.1 * unit("dab", seed, n, j)
        q = (k - at) / 0.05
        if 0 <= q < 1:
            return 2 if q < 0.15 or q > 0.85 else 3
    return None


def brood_path(k: float, seed: int, side: int, phase: float | None = None) -> tuple:
    """(x, y) of the duck with ducklings at ``k``: one slow crossing from one clump of reeds to the other, out of
    sight at both ends (so her line of ducklings swims in and out after her), never turning back."""
    x = -6 + 80 * k                                       # far enough that a line of five ducklings is out of sight too
    phase = unit("brood y", seed) if phase is None else phase
    y = 27 + 1.2 * math.sin(2 * math.pi * (k * 1.5 + phase))
    return (x if side > 0 else 64 - x), y


def ducks(visit, k: float, t: float, top: float) -> list:
    """[(kind, x, y, picture, facing right, splash)] for the ducks of a visit ``k`` of the way through it. ``y`` is
    the waterline under the duck (the bottom row of its picture); ``splash``: spray to draw round it. ``top``: the
    row (scene rows, may be above the scene) flying ducks come down from."""
    out = []
    side = -1 if visit.flip else 1
    if visit.flight == "brood":                           # the ducklings follow on her own track, 4 px apart
        x, y = brood_path(k, visit.seed, side)
        out.append(("hen", x, y, 1 if int(t * 1.5) % 4 == 0 else 0, side > 0, False))
        phase = unit("brood y", visit.seed)
        for n in range(1, len(visit.kinds)):              # x goes 80 px a whole visit: ``d`` px behind is d / 80 back
            dx, dy = brood_path(k - (6 + 4 * (n - 1)) / 80, visit.seed, side, phase)
            out.append(("duckling", dx, round(dy), int(t * 2 + n) % 2, side > 0, False))
        return out
    pair = len(visit.kinds) > 1
    for n, kind in enumerate(visit.kinds):
        q = min(1.0, max(0.0, k - 0.015 * n))
        def on_water(r):                                  # a pair keeps 10 px apart, one either side of their middle
            if pair:                                      # (drifting together: the same middle for both)
                r = min(1.0, max(0.0, (k - 0.08) / 0.85))
            cx, cy = _swim(r, visit.seed)
            if pair:
                cx = min(33.0, max(31.0, 32 + (cx - 32) * 0.3)) + (-5 if n == 0 else 5)
                cy += (-0.6 if n == 0 else 0.6)
            return cx, cy
        land = on_water(0.0)
        if q < 0.08:                                      # down from above the lake onto the water, a shallow glide
            r = q / 0.08
            x, y = land[0] - side * 12 * (1 - r), land[1] + (top - land[1]) * (1 - r) ** 1.5
            out.append((kind, x, y, 5 + int(t * 10 + n) % 3, side > 0, False))
            continue
        if q > 0.93:                                      # a run along the water, and away up
            r = (q - 0.93) / 0.07
            x0, y0 = on_water(1.0)
            x, y = x0 + side * 12 * r, y0 + (top - y0) * max(0.0, r - 0.15) ** 1.2 / 0.85 ** 1.2
            out.append((kind, x, y, 5 + int(t * 10 + n) % 3, side > 0, r < 0.2))
            continue
        r = (q - 0.08) / 0.85
        x, y = on_water(r)
        nx, _ = on_water(min(1.0, r + 0.01))
        dab = _dabbling(r, visit.seed, n)
        pic = dab if dab is not None else (1 if (t + n * 0.7) % 4 < 0.5 else 0)
        out.append((kind, x, y, pic, nx >= x, q < 0.1))
    return out


def sleeper(visit, t: float) -> tuple:
    """(kind, x, y, picture, facing right, splash) for a duck asleep, drifting a little."""
    x = 40.4 + math.sin(t * 0.05) * 0.4                   # beside the lilies, not on them
    return ("drake" if unit("which", visit.seed) < 0.5 else "hen"), x, 26 + int(unit("row", visit.seed) * 3), 4, not visit.flip, False


def heron(visit, k: float, t: float, top: float, spots=(33, 22), stand: int = 18) -> tuple:
    """(x, y top, picture) for the heron: a shallow glide down into the shallows facing the open water, a long stand,
    one strike, and away. Unflipped it faces left, standing at ``spots[0]``; flipped, right, at ``spots[1]``; its top
    on row ``stand``."""
    spot = spots[0] if not visit.flip else spots[1]
    away = 16 if not visit.flip else -16                  # it comes in from behind itself
    if k < 0.1:
        r = k / 0.1
        return spot + away * (1 - r), stand + (top - stand) * (1 - r), 2 + int(t * 5) % 3
    if k > 0.9:                                           # away the way it faces, up and out
        r = (1 - k) / 0.1
        return spot - away * (1 - r), stand + (top - stand) * (1 - r), 2 + int(t * 5) % 3
    strike = 0.45 + 0.2 * unit("strike", visit.seed)
    return spot, stand, 1 if strike <= k < strike + 0.03 else 0


def dragonfly(visit, k: float, t: float) -> tuple:
    """(x, y, picture): darts across over the water, stopping dead for a moment between darts."""
    hops = 5
    u = k * hops
    i, q = int(u), u - int(u)
    def spot(j):
        return 25 + (j / hops) * 14 + 2 * unit("df", visit.seed, j), 16 + 3 * unit("dfy", visit.seed, j)
    (x1, y1), (x2, y2) = spot(i), spot(i + 1)
    r = 0.0 if q < 0.6 else (q - 0.6) / 0.4
    x, y = x1 + (x2 - x1) * r, y1 + (y2 - y1) * r
    if visit.flip:
        x = 64 - x
    return round(x), round(y), 0 if r == 0.0 else int(t * 8) % 2       # wings held still while it hovers


def bats(visit, k: float, t: float) -> list:
    """[(x, y, picture)]: one or two bats flitting over the lake (between the reeds, above the water: clear of the
    time either side)."""
    out = []
    for n in range(1 + int(unit("bats", visit.seed) * 2)):
        ph = unit("bat", visit.seed, n) * 6.3
        x = 32 + 7 * math.sin(k * 2 * math.pi * 1.5 + ph) + 2 * math.sin(t * 3.1 + n)   # within 32 +- 9
        y = 14 + 4 * math.sin(k * 2 * math.pi * 2.3 + ph * 2) + 1.5 * math.sin(t * 5 + n)
        out.append((round(x), round(y), int(t * 12 + n) % 3))
    return out


def fish_ring(visit, k: float) -> tuple:
    """(x, y, radius): where a fish jumped, and how far its ring has spread."""
    return LEFT + unit("fish", visit.seed) * (RIGHT - LEFT), 25 + int(unit("fy", visit.seed) * 4), k * 4
