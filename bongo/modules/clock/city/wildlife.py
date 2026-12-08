"""Who comes to the city, and when (none of them always there, all of them rare): a pigeon landing on a roof ledge
by day, bobbing about and flying off; a herring gull gliding over in winter; bats over the roofs on summer
evenings; a plane's lights crossing high up at night. Worked out from the date and the time, so a restart (or
another Matrix) shows the same ones. (The people on the pavement are in ``people``.)

Whether a visit comes goes by the light at its own start, and by the weather when it is first seen, so one under way
at sunset, dusk or sunrise, or when a storm comes, runs on to its end (never cut off in view), and one kept away by
the weather stays away when it clears (never popping in part-way).

Places are on the 64 x 32 scene; ``above`` is how many rows of free sky the panel has over it (16 on a 64 x 64
panel), and the flyers use that sky (a y below 0 is up there). They keep to the black sky, clear of the buildings."""
from __future__ import annotations

import datetime as dt
import math

from ..seasonal.season import unit
from ..seasonal.visits import slot

# where bats may fly on the built-in 64 x 32 scene (x of the left of a 5 x 3 bat, y of its top), either side of the
# tower; a scene works out its own from its drawing (``bat_sky``)
BAT_SKY = ((13, 22, 0, 6), (37, 46, 0, 9))


def visitors(now: dt.datetime, season: str, f: float, light, weather, kept) -> list:
    """The visits going on at ``now``. ``light(s)``: (night, dusk or dawn) at ``s`` seconds after midnight; a visit
    comes by the light at its start. ``kept``: {visit: on show or not}, decided the first time a visit is seen (by
    the weather then), so the weather never cuts one off nor brings one in part-way."""
    day, s = now.date(), now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
    out = []
    def add(v, when, fair):
        if not v:
            return
        key = (v.who, day, v.start)
        if key not in kept:
            kept[key] = bool(when(*light(v.start)) and fair)
        if kept[key]:
            out.append(v)
    calm = weather.kind != "storm"
    add(slot("pigeons", day, s, 300, 0.3, (40, 90), (5, 200)), lambda night, dusky: not night, calm)
    if season == "winter":
        add(slot("gull", day, s, 400, 0.25, (8, 14), (5, 300)), lambda night, dusky: not night, calm)
    add(slot("plane", day, s, 600, 0.3, (12, 20), (10, 500)), lambda night, dusky: night,
        calm and not weather.wet and weather.kind != "fog")
    if 0.12 <= f <= 0.65:
        add(slot("bats", day, s, 200, 0.25, (15, 30), (5, 160)), lambda night, dusky: dusky and now.hour >= 12,
            not weather.wet)
    return out


def bat_sky(build: dict, ends: tuple) -> tuple:
    """BAT_SKY for a scene: the black sky either side of its tallest building, over the roofs (a row clear), each
    pocket at least a bat wide; the built-in one's if the drawing has no room."""
    tops = {}
    for x, y in build:
        tops[x] = min(y, tops.get(x, 99))
    if not tops:
        return BAT_SKY
    highest = min(tops.values())
    tall = [x for x, y in tops.items() if y <= highest + 2]
    lo, hi = min(tall), max(tall)
    out = []
    for a, b in ((ends[0], lo - 2), (hi + 1, ends[1] - 1)):
        roof = min((tops.get(x, 32) for x in range(a, b + 1)), default=32)
        if b - a + 1 >= 5 and roof >= 4:
            out.append((a, b - 4, 0, roof - 3))
    return tuple(out) or BAT_SKY


def pigeons(visit, k: float, t: float, ledges: list, above: int = 0) -> list:
    """[(x centre, y bottom, picture, facing right)]: a pigeon dropping straight down onto a ledge, bobbing, and
    flying straight up and off. ``ledges``: [(left, right, y)], each the run of roof a bird can stand on with nothing
    built over it."""
    left, right, y = ledges[int(unit("ledge", visit.seed) * len(ledges))]
    x = min(max((left + right) // 2, left + 2), right - 2)
    if k < 0.12 or k > 0.88:                              # straight down onto the ledge (and up again), from out of sight
        r = k / 0.12 if k < 0.12 else (1 - k) / 0.12
        top = -2 - above
        return [(x, round(top + (y - top) * r), 2 + int(t * 10) % 2, visit.flip)]
    return [(x, y, 1 if (t * 1.3) % 3 < 0.4 else 0, int(t / 4) % 2 == 0)]


def gull(visit, k: float, t: float, above: int = 0) -> tuple:
    """(x, y, picture, facing right): gliding across high over the roofs, a few slow wing beats: in the top rows of
    the scene (the scene leaves out any pixel over a building), or up in the sky above a tall panel."""
    x = 10 + 37 * k                                     # faded in and out over the scene's edges
    if visit.flip:
        x = 64 - x - 7
    y = 0 if above < 8 else 4 - min(above, 16) + 2 * math.sin(k * 5)
    return x, round(y), 1 if (t % 2.5) < 0.4 else 0, not visit.flip


def plane(visit, k: float, above: int = 0) -> tuple:
    """(x, y): its lights crossing high over the city: the top row on the scene (never on the mast top: the scene
    leaves that pixel out), up in the sky when there is sky above it."""
    x = 12 + 38 * k
    return (64 - x - 3 if visit.flip else x), (3 - above if above >= 3 else 0)


def bats(visit, k: float, t: float, above: int = 0, sky=BAT_SKY) -> list:
    """[(x, y, picture)]: one or two bats hawking over the black sky either side of the tower (one each side, so
    never close), up into the sky above the scene when there is some."""
    two = unit("bats", visit.seed) < 0.5 and len(sky) > 1
    sides = tuple(range(len(sky)))[:2] if two else (int(unit("bat side", visit.seed) * len(sky)),)
    out = []
    for n, side in enumerate(sides):
        x0, x1, y0, y1 = sky[side]
        if above >= 3:                                    # sky above: up there, well away from the time
            y0, y1 = y0 - above + 2, min(y1, 4)
        ph = unit("bat", visit.seed, n) * 6.3
        x = (x0 + x1) / 2 + (x1 - x0) / 2 * math.sin(k * 2 * math.pi * 1.5 + ph + 0.6 * math.sin(t * 3.1 + n))
        y = (y0 + y1) / 2 + (y1 - y0) / 2 * math.sin(k * 2 * math.pi * 2.3 + ph * 2 + 0.5 * math.sin(t * 5 + n))
        out.append((min(x1, max(x0, round(x))), min(y1, max(y0, round(y))), int(t * 12 + n) % 3))
    return out
