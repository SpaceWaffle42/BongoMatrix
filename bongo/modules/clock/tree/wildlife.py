"""Who comes to the tree, and when: a robin on its branch by day; butterflies on warm, still spring and summer
days; fireflies on summer nights. The slots, the robin and the butterflies are shared with the other Seasonal scenes
(``seasonal.visits``); what is the tree's own is here."""
from __future__ import annotations

import datetime as dt
import math

from ..seasonal.season import unit
from ..seasonal.visits import butterflies, flying, slot

ROBIN_EVERY, FLY_EVERY, GLOW_EVERY = 180, 150, 600                 # seconds between each one's chances to turn up
ROBIN_CHANCE = {"winter": 0.6, "autumn": 0.45, "spring": 0.35, "summer": 0.15}


def visitors(now: dt.datetime, season: str, f: float, night: bool, dusky: bool, weather) -> list:
    """The visits going on at ``now`` (each at most once)."""
    day, s = now.date(), now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
    out = []
    if not night and weather.kind != "storm":
        robin = slot("robin", day, s, ROBIN_EVERY, ROBIN_CHANCE[season], (45, 120))
        if robin:
            out.append(robin)
    still = not weather.wet and weather.kind not in ("snow", "fog") and weather.wind == 0
    if still and not night and not dusky and flying(f):
        fly = slot("butterfly", day, s, FLY_EVERY, 0.5, (14, 20), (5, 120), butterflies(f))
        if fly:
            out.append(fly)
    if night and 0.22 <= f <= 0.48 and not weather.wet:   # summer nights, now and then, a few minutes at a time
        glow = slot("fireflies", day, s, GLOW_EVERY, 0.5, (150, 360), (10, 200))
        if glow:
            out.append(glow)
    return out


def firefly_spots(t: float, count: int = 6):
    """(x, y, phase) of each firefly: drifting slowly about below the crown, each blinking in its own time."""
    for i in range(count):
        x = 10 + unit("ff", i, 0) * 44 + 2.5 * math.sin(t * 0.25 + i * 1.7)
        y = 18 + unit("ff", i, 1) * 10 + 1.5 * math.cos(t * 0.2 + i)
        yield round(x), round(y), unit("ff", i, 2) * 4
