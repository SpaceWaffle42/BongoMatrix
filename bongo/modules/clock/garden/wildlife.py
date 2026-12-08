"""Who comes to the garden, and when (none of them always there): the robin on the spade handle by day; butterflies
on warm, still days while they fly; bumblebees working the flowers; a blackbird on the lawn, more often after rain,
tugging at a worm; snails out in the wet; a hedgehog crossing at night from spring to autumn (never in winter: it is
hibernating); glow-worms glowing on a few June and July nights. Worked out from the date and the time, so a restart
(or another Matrix) shows the same ones."""
from __future__ import annotations

import datetime as dt
import math

from ..seasonal.season import unit
from ..seasonal.visits import butterflies, flying, slot
from .year import BASE

ROBIN_CHANCE = {"winter": 0.3, "autumn": 0.225, "spring": 0.175, "summer": 0.075}   # half the tree's: the garden has more visitors
WIDTH = 64


def visitors(now: dt.datetime, season: str, f: float, night: bool, dusky: bool, weather, flowering: bool) -> list:
    """The visits going on at ``now`` (each kind at most once). ``flowering``: some flowers are open."""
    day, s = now.date(), now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
    out = []
    still = not weather.wet and weather.kind not in ("snow", "fog") and weather.wind == 0
    def add(v):
        if v:
            out.append(v)
    if not night and weather.kind != "storm":
        add(slot("robin", day, s, 180, ROBIN_CHANCE[season], (45, 120)))
        add(slot("blackbird", day, s, 240, 0.28 if weather.wet else 0.12, (18, 30), (5, 200)))
    if still and not night and not dusky and flying(f):
        add(slot("butterfly", day, s, 150, 0.25, (14, 20), (5, 120), butterflies(f)))
    if still and not night and not dusky and flowering and 0.08 <= f <= 0.62:
        add(slot("bees", day, s, 120, 0.25, (20, 36), (5, 80)))
    if (weather.wet or weather.kind == "fog") and 0.04 <= f <= 0.70:
        add(slot("snail", day, s, 300, 0.25, (120, 240), (5, 50)))
    if night and 0.08 <= f <= 0.62 and weather.kind != "storm":
        add(slot("hedgehog", day, s, 600, 0.2, (40, 70), (10, 500)))
    if night and 0.27 <= f <= 0.40 and not weather.wet:
        add(slot("glowworms", day, s, 900, 0.22, (300, 600), (10, 280)))
    return out


def blackbird(k: float, flip: bool) -> tuple:
    """(x, y, picture) for the blackbird ``k`` of the way through its visit: it flies down onto the lawn's edge,
    hops along the front of the bed, stops to tug at a worm, hops on, then flies off. Pictures: 0 stand, 1 hop,
    2 head down, 3 pulling, 4 and 5 wing beats."""
    start, stop = 10, WIDTH - 17
    if flip:
        start, stop = stop, start
    if k < 0.12:                                            # flying down
        q = k / 0.12
        x = start - 12 * (1 - q) * (1 if not flip else -1)
        return x, BASE - 4 - round(4 * (1 - q)), 4 + int(k * 60) % 2   # low: below the time and the 2 px round it
    if k > 0.9:                                             # and away
        q = (k - 0.9) / 0.1
        x = stop + 14 * q * (1 if not flip else -1)
        return x, BASE - 4 - round(4 * q), 4 + int(k * 60) % 2
    q = (k - 0.12) / 0.78
    x = start + (stop - start) * (0.5 * q if q < 0.4 else 0.2 if q < 0.6 else 0.2 + (q - 0.6) * 2)
    if 0.4 <= q < 0.6:                                      # the worm
        r = (q - 0.4) / 0.2
        return x, BASE - 4, 2 if r < 0.4 else 3 if r < 0.8 else 0
    hop = int(q * 40) % 3 == 0
    return x, BASE - 4 - (1 if hop else 0), 1 if hop else 0


def hedgehog(k: float, flip: bool) -> tuple:
    """(x, y, picture): trundling across the front of the bed, stopping halfway for a sniff."""
    q = k if k < 0.45 else 0.45 if k < 0.6 else k - 0.15
    x = -8 + (WIDTH + 8) * q / 0.85
    if flip:
        x = WIDTH - x - 7
    pic = 2 if 0.45 <= k < 0.6 else int(k * 120) % 2
    return round(x), BASE - 2, pic


def snail(k: float, flip: bool, seed: int) -> tuple:
    """(x, y, picture): a slow few pixels along the front edge of the bed (it stretches as it goes)."""
    x0 = 21 if unit("snail", seed) < 0.5 else 36
    x = x0 + (5 * k if not flip else 5 - 5 * k)
    return round(x), BASE - 2, int(k * 20) % 2


def bees(k: float, t: float, seed: int, flowers: list) -> list:
    """[(x, y, picture)] for one to three bumblebees going from open flower to flower (``flowers``: [(x, y)])."""
    out = []
    count = 1 + int(unit("bees", seed) * 3)
    for n in range(count):
        hops = 4
        stops = [flowers[int(unit("bee", seed, n, h) * len(flowers))] for h in range(hops)]
        come = 18 + 28 * unit("bee", seed, n, "in")                 # down from above the bed and away up again,
        go = 18 + 28 * unit("bee", seed, n, "out")                  # never beside it where the time is
        path = [(come, -3), *stops, (go, -3)]
        u = (k * (len(path) - 1) + n * 0.17) % (len(path) - 1)
        i, q = int(u), u - int(u)
        (x1, y1), (x2, y2) = path[i], path[i + 1]
        if q < 0.45:                                        # a moment on the flower
            x, y = x1, y1 - 1
        else:
            r = (q - 0.45) / 0.55
            x = x1 + (x2 - x1) * r + math.sin(t * 7 + n) * 0.8
            y = y1 + (y2 - y1) * r - 2 * math.sin(r * math.pi) - 1
        out.append((round(x) - 1, round(y), int(t * 16 + n) % 2))
    return out


def glowworm_spots(seed: int) -> list:
    """Where the glow-worms glow tonight: two to four spots low on the lawn and the front of the bed."""
    spots = ((16, 29), (21, 28), (44, 28), (50, 29), (31, 28), (39, 28))
    count = 2 + int(unit("glow", seed) * 3)
    picks = sorted(spots, key=lambda p: unit("glow", seed, p))
    return [(x, y, unit("glow", seed, x) * 3) for x, y in picks[:count]]
