"""People on the street: tiny walkers (a light head over a coat) along the pavement and the edge of the road, both
ways, at a walking pace (a pixel every 0.3-0.5 s). Busiest in the weekday rush hours and at lunchtime, a few in the
evening, hardly anyone in the small hours, half as many in rain or snow.

They step onto the crossing by the signal only in its walking time (a second into red, with enough of it left to
get across at the slowest pace); both ways cross every red. They wait for it a step back from it, inside the street.
They keep six columns behind anyone ahead going their way, and never walk through anybody: meeting someone coming
the other way, the later one slips by behind them, unseen while they share a column or stand next to each other
(never more than 1.5 s). On their way to the crossing they wait a while at the edge of a vehicle standing in the
street; one driving past hides them for a moment, and so does a queue they walk past once over the crossing (they
never stop on it). Nobody sets off into a full queue, and a walk never ends on the pavement: anyone who
has been out too long walks off the way they came (or on, once over the crossing).

Like the traffic, it runs on the epoch's seconds, and each slot's plan is made once, with the weather then. The
traffic is worked out first and people go round it; it never waits for them, as they are only ever on the crossing
in its walking time, when nothing may cross the line."""
from __future__ import annotations

from ..seasonal.season import unit
from . import traffic

EVERY = 4.0               # seconds between chances for someone to set off from one end of the street
STEP = traffic.STEP
APART = 2                 # columns between two people seen: one empty pixel at least
FOLLOW = 6                # columns behind someone ahead going the same way (room for a passer to be seen between)
SLOWEST = 1 / 0.45        # px/s: the slowest walker (a pixel every 0.3-0.45 s), for the time it takes to get across
PATIENCE = 12.0           # seconds someone waits at a standing vehicle before walking on behind it
QUEUE = 4                 # nobody sets off while this many going their way are still on the street
LONGEST = 75.0            # seconds out before someone walks off (then at most 20 s more: the street is 40 px)
SEEN = 25                 # slots back someone may still be walking: (75 + 20) s / 4 s, and one over
BEHIND = 2 * SEEN         # after a restart, worked out from this many slots before the first one seen
ASIDE = 1000.0            # (added to x while someone slips by behind another, unseen)
NEAR = 12                 # columns: nobody this close, either way or waiting in a line, wears the same coat
COATS = ((70, 160, 150), (122, 160, 96), (160, 122, 176), (176, 140, 100), (220, 140, 170),   # muted, unlike the cars
         (90, 170, 210), (210, 120, 60), (190, 190, 110))
HEAD = (232, 184, 140)                    # warmer than any vehicle's lamp


def busy(hour: int, weekday: bool) -> float:
    """The chance someone sets off in a slot, by the hour."""
    if hour < 6:
        return 0.015
    if weekday and (7 <= hour < 9 or 17 <= hour < 19):
        return 0.4                                           # (more, as the traffic hides some)
    if weekday and 12 <= hour < 14:
        return 0.3
    if hour >= 22:
        return 0.04
    if hour >= 19:
        return 0.1
    return 0.15 if weekday else 0.2


def plan(n: int, tz, weather):
    """Who sets off in slot ``n`` (epoch seconds // EVERY): (start step, +1 going right or -1 going left, speed px/s,
    coat wanted) or None, with ``weather`` the reading when the plan is made (the coat is settled by ``coat_for``)."""
    t0 = n * EVERY + unit("walk when", n) * EVERY * 0.8
    when = traffic.local(t0, tz)
    chance = busy(when.hour, when.weekday() < 5) * (0.5 if weather.kind in ("rain", "storm", "snow") else 1.0)
    if unit("walker", n) >= chance:
        return None
    pace = 0.3 + 0.15 * unit("pace", n)                      # seconds per pixel: a natural walk
    coat = (2 * n + (unit("coat", n) < 0.5)) % len(COATS)
    return round(t0 / STEP), 1 if unit("way", "walker", n) < 0.5 else -1, 1 / pace, coat


def at_step(walk_, k: int):
    """Where someone on ``walk_`` ((k0, way, xs)) is at step ``k``: x (plus ASIDE while unseen), or None once gone;
    before setting off they wait at their end of the street."""
    k0, _, xs = walk_
    return xs[max(0, k - k0)] if k - k0 < len(xs) else None


def may_cross(t: float, places=traffic.PLACES) -> bool:
    """Whether someone may set off across the crossing at ``t``: in its walking time, with enough of it left to get
    from their waiting place to the far side at the slowest pace (and a little over)."""
    left = traffic.CYCLE[0][1] - t % traffic.PERIOD
    return traffic.walk_phase(t) and left >= (places.crossing[1] - places.crossing[0] + 4) / SLOWEST + 0.5


def walk(k0: int, way: int, v: float, others: list, standing, places=traffic.PLACES) -> list:
    """x at each step from step ``k0`` until off the street (plus ASIDE while slipping by, unseen, behind someone
    coming the other way); ``others``: [(k0, way, xs)] of the people already on their way, whom this one keeps clear
    of; ``standing(k)``: the columns (first, last) of vehicles standing still at step ``k``."""
    (enter, leave), (c0, c1) = places.ends, places.crossing
    x = enter - 1.0 if way > 0 else leave + 1.0
    gate = range(c0 - 1, c1 + 2)                             # stepping in here is setting off across
    over = c0 if way > 0 else c1
    xs, waited, aside, off = [x], 0, False, None
    for i in range(int(2 * LONGEST / STEP)):
        k = k0 + i
        seen, ahead = [], []
        for o in others:
            ox = at_step(o, k + 1)
            if ox is None:
                continue
            if ox < ASIDE / 2:
                seen.append(ox)
            if o[1] == way and ((ox % ASIDE) - x) * way >= 0:
                ahead.append(ox % ASIDE)
        if off is None and i * STEP >= LONGEST:              # out too long: walk off, the way they came if the
            off = way if (x - (c1 if way > 0 else c0)) * way > 0 else -way   # crossing is still ahead
        if off is not None:
            x += off * v * STEP
            hidden = any(abs(round(x) - round(ox)) < APART for ox in seen)
            xs.append(x + ASIDE if hidden else x)
            if not enter - 1 <= x <= leave + 1:
                break
            continue
        want = x + way * v * STEP
        for ox in ahead:                                     # someone ahead going the same way: keep behind
            want = x + way * max(0.0, min((want - x) * way, (ox - x) * way - FOLLOW))
        if not aside:
            if round(x) not in gate and round(want) in gate and not may_cross(k * STEP, places):
                want = x                                     # wait for the crossing's walking time
            here = round(x)
            blocked = any(a <= round(want) <= b and not a <= here <= b for a, b in standing(k + 1))
            waited = waited + 1 if blocked else 0
            if blocked and waited * STEP < PATIENCE and (x - over) * way < 0:
                want = x                                     # a vehicle standing in the way: wait at its edge a while
                                                             # (over the crossing they walk on: nobody stops on it)
        aside = any(abs(round(want) - round(ox)) < APART for ox in seen) and enter <= round(want) <= leave
        x = want                                             # (meeting someone: slip by behind them, unseen)
        xs.append(x + ASIDE if aside else x)
        if not enter - 1 <= x <= leave + 1:
            break
    return xs


def coat_for(wanted: int, k0: int, xs: list, others: list) -> int:
    """The coat for someone walking ``xs`` from step ``k0``: ``wanted`` unless someone who comes within NEAR columns
    of them (``others``: [(k0, xs, coat)], going either way, waiting or not) wears it; then the coat worn least near
    them (fewest steps within NEAR of a wearer: none, wherever there is a coat like that)."""
    near = [0] * len(COATS)
    for o0, oxs, oc in others:
        for k in range(max(k0, o0), min(k0 + len(xs), o0 + len(oxs))):
            a, b = xs[k - k0], oxs[k - o0]
            if a < ASIDE / 2 and b < ASIDE / 2 and abs(round(a) - round(b)) <= NEAR:
                near[oc] += (NEAR + 1 - abs(round(a) - round(b))) ** 2   # (closer counts more)
    return min(((wanted + i) % len(COATS) for i in range(len(COATS))), key=lambda c: near[c])


class Pavement:
    """The walks, each worked out once, keeping clear of everyone set off before and of the vehicles standing in
    ``street`` (a traffic.Street)."""

    def __init__(self, street):
        self.walks: dict = {}
        self.street = street

    def walk_of(self, n: int, weather):
        """(coat, start step, xs, way) for slot ``n``, or None if nobody set off in it."""
        if n in self.walks:
            return self.walks[n]
        first = n
        while first > n - BEHIND and first - 1 not in self.walks:
            first -= 1
        out = None
        for m in range(first, n + 1):
            p = plan(m, self.street.tz, weather)
            out = None
            if p is not None:
                k0, way, v, coat = p
                others = [(w[1], w[3], w[2]) for q in range(m - SEEN, m) if (w := self.walks.get(q))]
                on = sum(1 for o in others if o[1] == way and (x := at_step(o, k0)) is not None
                         and self.street.places.ends[0] - 1 <= x % ASIDE <= self.street.places.ends[1] + 1)
                if on < QUEUE:                               # (a full queue: nobody more sets off)
                    self.street.ahead_to(k0 * STEP + LONGEST + 25, weather)   # (the vehicles it may meet)
                    xs = walk(k0, way, v, others, self.street.standing, self.street.places)
                    near = [(w[1], w[2], w[0]) for q in range(m - SEEN, m) if (w := self.walks.get(q))]
                    out = (coat_for(coat, k0, xs, near), k0, xs, way)
            self.walks[m] = out
        if len(self.walks) > 600:
            for old in [k for k in self.walks if not n - 4 * BEHIND < k <= n]:
                del self.walks[old]
        return out

    def people(self, t: float, weather) -> list:
        """[(x, coat)] for everyone seen on the pavement at ``t`` (epoch seconds)."""
        out = []
        slot = int(t // EVERY)
        ends = self.street.places.ends
        for n in range(slot - SEEN, slot + 1):
            w = self.walk_of(n, weather)
            if w is None:
                continue
            coat, k0, xs, _ = w
            i = round(t / STEP) - k0
            if 0 <= i < len(xs) and ends[0] <= round(xs[i]) <= ends[1]:     # (not while unseen)
                out.append((round(xs[i]), COATS[coat]))
        return out
