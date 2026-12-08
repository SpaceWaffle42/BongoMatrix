"""The street: a UK traffic light (red, red and amber, green, amber, round again) and the cars, buses and
bicycles going by, busier in the rush hours and nearly empty in the small hours.

The street is one way: everything goes right. A vehicle stops with its front at the line unless the light is green,
or amber after green; on late green or amber only one that will be past the signal before red goes on. It never
comes closer than 2 px behind the one ahead, so on red they queue, wait through red and amber, and move off on green
with the gaps kept.

It runs on the epoch's seconds (``now.timestamp()``), not the wall clock, so it goes on unbroken over midnight and
when the clocks change. Each few seconds is a slot a vehicle may set off in. A slot's plan (whether anyone sets off,
who, how fast) is made once, the first time it is needed, with the weather then (snow or a storm: fewer; wet or
snow: no cyclists) and the local hour and weekday of its set-off; a new weather reading changes who sets off next,
never who is already on the street. The drives are worked out from the plans, so a restart, or another Matrix,
shows the same street."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from ..seasonal.season import unit

# the light's sequence (seconds): red, red and amber, green, amber; 27 s divides the day
CYCLE = (("red", 10.0), ("red_amber", 2.0), ("green", 12.0), ("amber", 3.0))
PERIOD = sum(s for _, s in CYCLE)
GO = ("green", "amber")   # a vehicle may cross the line on these (amber only ever follows green)
EVERY = 3.6               # seconds between chances for a vehicle to set off (divides the day)
SPEED = {"car": 12.0, "bus": 8.0, "cyclist": 5.0}
GAP = 2                   # empty pixels kept behind the vehicle ahead
STEP = 0.1                # seconds per step of a drive
LONGEST = 90.0            # seconds: no drive lasts longer (the longest in a rush hour is about 30 s)
BEHIND = 60               # slots looked back over: what may still be on the street, and as much again after a restart
WALK_FROM = 1.0           # seconds into red before people may step onto the crossing (late-amber traffic is past)


@dataclass(frozen=True)
class Places:
    """The street's places, read from the drawing (these are the built-in one's): its ends on the road, the stop line
    (a front stops at ``stop`` - 1), the signal's far side, the crossing's columns, and each vehicle's length."""
    ends: tuple = (13, 51)
    stop: int = 40
    signal: int = 47
    crossing: tuple = (44, 48)
    length: dict = field(default_factory=lambda: {"car": 7, "bus": 12, "cyclist": 5})


PLACES = Places()


def light(t: float) -> str:
    """Which lamps are lit at ``t`` seconds: "red", "red_amber", "green" or "amber"."""
    k = t % PERIOD
    for name, length in CYCLE[:-1]:
        if k < length:
            return name
        k -= length
    return CYCLE[-1][0]


def until_red(t: float) -> float:
    """Seconds from ``t`` until the light next turns red."""
    return PERIOD - t % PERIOD


def walk_phase(t: float) -> bool:
    """The crossing's walking time: from a second into red to the end of red. People step onto the crossing only in
    it; no vehicle crosses the line in red, and one that went on late amber is past the signal by then."""
    return light(t) == "red" and t % PERIOD >= WALK_FROM


def busy(hour: int, weekday: bool) -> float:
    """The chance a vehicle sets off in a slot, by the hour: in the rush hours most slots (one every 3-4 s)."""
    if hour < 5:
        return 0.025
    if weekday and (7 <= hour < 10 or 16 <= hour < 19):
        return 0.85
    if hour < 7 or hour >= 22:
        return 0.09
    return 0.2


def local(t: float, tz) -> dt.datetime:
    """The wall-clock time at epoch second ``t``."""
    return dt.datetime.fromtimestamp(t, tz or dt.timezone.utc)


def plan(n: int, tz, weather, places=PLACES):
    """Who sets off in slot ``n`` (epoch seconds // EVERY): (kind, start step, speed, colour) or None, with
    ``weather`` the reading when the plan is made."""
    t0 = n * EVERY + unit("when", n) * EVERY * 0.8
    when = local(t0, tz)
    hour = when.hour
    chance = busy(hour, when.weekday() < 5) * (0.5 if weather.kind in ("snow", "storm") else 1.0)
    if unit("car", n) >= chance:
        return None
    r = unit("kind", n)
    kind = ("bus" if r < 0.12 and not 1 <= hour < 6 else
            "cyclist" if r < 0.27 and not weather.wet and weather.kind != "snow" and 6 <= hour < 22 else "car")
    return kind, round(t0 / STEP), SPEED[kind] * (0.85 + 0.3 * unit("speed", n)), int(unit("colour", n) * 4)


def drive(kind: str, k0: int, v: float, ahead, places=PLACES) -> list:
    """Where a vehicle is (x of its back) at each step from step ``k0`` until it has left the street; ``ahead``:
    the drive of the one in front, (k0, xs), or None."""
    n = places.length[kind]
    line = places.stop - n                               # x when its front is at the line
    x = places.ends[0] - n - 1.0                         # just off the street's left end
    gone = places.ends[1] + 1
    xs = []
    for i in range(int(LONGEST / STEP)):
        k = k0 + i
        pace = v
        if ahead and 0 <= k - ahead[0] < len(ahead[1]):     # (the one ahead set off first; once gone, no limit)
            j = k - ahead[0]
            x = min(x, ahead[1][j] - GAP - n)
            if j + 1 < len(ahead[1]) and ahead[1][j] - x < GAP + n + 3 * v * STEP:   # close behind: its pace
                pace = min(v, (ahead[1][j + 1] - ahead[1][j]) / STEP)
        xs.append(x)
        if x >= gone:
            break
        want = x + v * STEP
        go = light(k * STEP) in GO and light((k + 1) * STEP) in GO
        if go and until_red(k * STEP) < 4:               # late green or amber: only if it clears the signal before red
            go = pace > 0 and (places.signal + 1 - x) / pace <= until_red(k * STEP)
        if x <= line < want and not go:
            want = line                                  # red, or red and amber, or too late on amber: wait
        x = want
    return xs


class Street:
    """The vehicles' drives, each worked out once, behind the drive of the one before it exactly as that is shown
    (so nothing ever runs into the one ahead). ``tz``: the Matrix's time zone, for the hour and weekday of a slot."""

    def __init__(self, tz=None, places=PLACES):
        self.tz, self.places = tz, places
        self.drives: dict = {}
        self.still: dict = {}           # step -> [(first, last)] columns of vehicles standing there then
        self.cursor = None              # (next drive slot, next walk slot, first slot) while it is worked out in order

    def drive_of(self, n: int, weather):
        """(kind, colour, k0, xs) for slot ``n``, or None if nobody set off in it."""
        if n in self.drives:
            return self.drives[n]
        first = n
        while first > n - BEHIND and first - 1 not in self.drives:
            first -= 1
        ahead, m = None, first - 1
        while m in self.drives:                              # the last one already on its way
            if (d := self.drives[m]) is not None:
                ahead = (d[2], d[3])
                break
            m -= 1
        out = None
        for m in range(first, n + 1):
            p = plan(m, self.tz, weather, self.places)
            out = None
            if p is not None:
                kind, k0, v, colour = p
                xs = drive(kind, k0, v, ahead, self.places)
                ahead, out = (k0, xs), (kind, colour, k0, xs)
                self.standing_spells(kind, k0, xs)
            self.drives[m] = out
        if len(self.drives) > 600:
            for old in [k for k in self.drives if not n - 3 * BEHIND < k <= n + BEHIND]:
                del self.drives[old]
            low = (n - 3 * BEHIND) * EVERY / STEP
            for k in [k for k in self.still if k < low]:
                del self.still[k]
        return out

    def standing_spells(self, kind, k0, xs) -> None:
        """Note where this drive stands still (two steps or more at one place), once."""
        n = self.places.length[kind]
        for i in range(1, len(xs)):
            if xs[i] == xs[i - 1]:
                self.still.setdefault(k0 + i, []).append((round(xs[i]), round(xs[i]) + n - 1))

    def standing(self, k: int) -> list:
        """[(first, last)] columns of vehicles standing still at step ``k`` (of those worked out so far)."""
        return self.still.get(k, ())

    def vehicles(self, t: float, weather) -> list:
        """[(kind, x of its back, colour)] for everything on the street at ``t`` (epoch seconds), each going right."""
        out = []
        slot = int(t // EVERY)
        for n in range(slot - BEHIND, slot + 1):
            d = self.drive_of(n, weather)
            if d is None:
                continue
            kind, colour, k0, xs = d
            i = t / STEP - k0
            if i < 0 or i >= len(xs) - 1:
                continue
            a = int(i)
            x = xs[a] + (xs[a + 1] - xs[a]) * (i - a)
            if x + self.places.length[kind] > self.places.ends[0] and x <= self.places.ends[1]:
                out.append((kind, x, colour))
        return out

    def ahead_to(self, t: float, weather) -> None:
        """Work out every slot up to ``t`` (epoch seconds), so the drives standing still then are known."""
        self.drive_of(int(t // EVERY), weather)


def headlights(kind: str, x: float, places=PLACES) -> tuple:
    """(front x, back x) of a vehicle's lamps."""
    return round(x) + places.length[kind] - 1, round(x)
