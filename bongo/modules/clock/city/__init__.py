"""Seasonal city: a street of five buildings, the office tower in the middle, through the year and the day.

The windows light up through the evening, each in its own time from about sunset (sooner on a dull day) and go
dark again between ten and half past one; a few stay on all night, and on dark winter mornings some come on before
the sun is up. A television flickers here and there (gently). The office tower's windows are lit in the working
day's darkness on weekdays (not on bank holidays), going dark floor by floor until the last is off by seven. From
December to Twelfth Night a few windows have festive lights. The street lamps come on at dusk, the UK traffic light
runs red, red and amber, green, amber, and the traffic stops for it, busiest in the rush hours. The street trees
come into leaf, turn and go bare. Weather comes from the last cached OpenWeather reading (``seasonal.sky``): a wet
road shines under the lamps and headlights, snow lies on the roofs, fog hides the upper floors, the trees sway in
the wind, and in a storm the lightning catches the skyline's outline. Visitors come and go (``wildlife``): pigeons,
a winter gull, bats, a plane's lights; on a tall panel the flyers use the sky above the street. People walk along the
pavement (``people``), busiest in the rush hours and at lunchtime. On a panel under 32 rows the street shows.

Every picture is an Animator drawing (``resources/animator/city_*.json`` and the shared ``seasonal_bat``):
``city_scene`` has the layers Buildings, Windows (homes: one pixel a window), Offices (the tower's windows),
Road, Lamps (the most coloured pixel of each is its lamp; the rest is the pole), Signal (the red, amber and green
lamps, red at the top), Trees and Perch (hidden: the ledges pigeons land on). A window under the signal, a lamp or a
tree is left out. The street is read from the drawing: its ends from the Road, the stop line and the crossing from
the Signal, the vehicles' lengths from their drawings. Save your own over any of them and the clock uses it; one
saved as a single layer is all buildings.
"""
from __future__ import annotations

import datetime as dt
import math
import time

from PIL import Image

from bongo import holidays, sprites

from ..seasonal import sky, visits
from ..seasonal.scene import COMMON_CHOICES, COMMON_DEFAULTS, H, SNOW_LYING, W, SeasonalScene, lit, load_art
from ..seasonal.season import dim, mix, season_name, season_time, unit
from . import people, traffic, wildlife

FROST = (210, 230, 255)
WARM, AMBER, TV, OFFICE = (255, 214, 122), (240, 168, 72), (140, 176, 255), (232, 240, 255)
FESTIVE = ((255, 60, 60), (60, 220, 90), (255, 200, 60), (230, 80, 200))   # magenta: not mistaken for a TV
LAMP_ON, POOL = (255, 240, 190), (255, 214, 120)                              # a whiter head than any window
SIGNAL = {"red": (255, 48, 48), "amber": (255, 176, 32), "green": (48, 230, 96)}
HEAD, TAIL = (255, 255, 235), (255, 64, 48)          # a white headlamp: never mistaken for a person's head
AUTUMN, TRUNK = ((232, 160, 60), (206, 110, 46), (150, 80, 40)), (90, 66, 50)   # trunk and bare twigs: dark on the walls
FLASH = (235, 240, 255)
BANK_HOLIDAYS = ("new_year_bank_holiday_uk", "good_friday", "easter_monday", "may_bank_holiday_uk", "spring_bank_holiday_uk",
                 "summer_bank_holiday_uk", "christmas_bank_holiday_uk", "boxing_day_bank_holiday_uk")
VEHICLES = {"car": "city_car", "bus": "city_bus", "cyclist": "city_cyclist"}
CRITTERS = tuple(VEHICLES.values()) + ("city_pigeon", "city_gull", "city_plane", "seasonal_bat")
LIGHT_ROWS = {"red": ("red",), "red_amber": ("red", "amber"), "green": ("green",), "amber": ("amber",)}
WARM_UP = 0.025                   # seconds a frame spends catching the street up after a jump in time
STREETS: dict = {}                # worked-out streets, shared by every city screen: (time zone, street) -> (Street, Pavement)


def flicker(t: float, seed) -> float:
    """A television's light: changes at most twice a second, never fully dark (no harsh flashing)."""
    return 0.78 + 0.22 * (0.5 + 0.5 * math.sin(int(t * 2) * 1.7 + unit("tv", seed) * 6.3))


def is_holiday(day: dt.date) -> bool:
    """A bank holiday (England and Wales), from the Holidays module's own list."""
    for rule in BANK_HOLIDAYS:
        try:
            if holidays.next_date(rule, day) == day:
                return True
        except ValueError:                                # (a rule the list doesn't have: not a holiday)
            continue
    return False


def festive(day: dt.date) -> bool:
    """Festive lights: from the first of December (24 days before Christmas, as the Holidays module has it) to
    Twelfth Night. Calendar dates, whichever the hemisphere."""
    since = day - dt.timedelta(days=12)
    try:
        christmas = holidays.next_date("christmas", since)
    except ValueError:
        christmas = dt.date(since.year, 12, 25)
    return -24 <= (day - christmas).days <= 12


class SeasonalCity(SeasonalScene):
    """Seasonal city: a street through the evening and the year, with its traffic, weather and visitors."""
    defaults = dict(COMMON_DEFAULTS)
    choices = dict(COMMON_CHOICES)
    basic = ("hemisphere", "show_time", "time_place", "weather", "wildlife")
    bottom_short = True             # on a short panel the street, and who is on it, are what show
    # show_off: "pigeons", "gull", "plane", "bats", or a vehicle ("car", "bus", "cyclist") driving along on its own
    SHOW_LENGTH = {"pigeons": 40, "gull": 12, "plane": 16, "bats": 20}

    def setup(self):
        art = sprites.load("city_scene")
        self.build, self.road, self.trees = lit(art.layer("Buildings")), lit(art.layer("Road")), lit(art.layer("Trees"))
        lamps, signal = lit(art.layer("Lamps")), lit(art.layer("Signal"))
        homes, offices, perch = lit(art.layer("Windows")), lit(art.layer("Offices")), lit(art.layer("Perch"))
        if not (self.build or self.road or self.trees or lamps or signal or homes or offices):
            self.build = lit(art.frame(0))                   # saved as one layer: all of it is buildings
        front = set(lamps) | set(signal) | set(self.trees)                  # a window never shows through these
        self.homes = {p: c for p, c in homes.items() if p not in front}
        self.offices = {p: c for p, c in offices.items() if p not in front}
        head = max(lamps.values(), key=lambda c: max(c) - min(c), default=None)
        self.lamp_heads = [p for p, c in lamps.items() if c == head]
        self.lamps = lamps                                                 # by day the head shows unlit
        near = {(x + dx, y + dy) for (x, y) in signal for dx in (-1, 0, 1) for dy in (-1, 0, 1)}
        self.plain = {p for p in self.homes if p in near}                 # beside the signal: warm white only
        festive_ = sorted((unit("festive", p), p) for p in self.homes if p not in self.plain)
        self.festive = {p for _, p in festive_[:sum(unit("festive", p) < 0.2 for p in self.homes)]}
        lamps_ = sorted((p for p, c in signal.items() if max(c) - min(c) > 40), key=lambda p: p[1])   # coloured: the lamps
        self.signal = signal
        self.signal_lamps = dict(zip(("red", "amber", "green"), lamps_))
        self.critters = load_art(CRITTERS)
        self.places = self.street_places(signal)
        bx = [x for x, _ in self.build] or [15, 49]
        self.back = (min(bx), max(bx))                       # vehicles show above the road only in front of these
        self.bat_sky = wildlife.bat_sky(self.build, self.places.ends)
        self.ledges = [self.ledge(p) for p in sorted(perch) if p[1] > 0]
        self.ledges = [l for l in self.ledges if l[1] - l[0] >= 4] or [(22, 26, 8)]
        self.over_roofs = {(x, y - 1) for (x, y) in self.build} | set(self.build)   # (flyers never on a building)
        self.outline = [(x, y) for (x, y) in self.build if y < H - 3 and any(q not in self.build for q in ((x, y - 1), (x - 1, y), (x + 1, y)))]
        self.roofs = {}
        for (x, y) in self.build:
            if y < self.roofs.get(x, 99):
                self.roofs[x] = y
        xs = [x for x, _ in self.build] + [x for x, _ in lamps] + [x for x, _ in signal] or [24, 40]
        self.left, self.right = min(xs), max(xs)
        self.tree_top = min((y for _, y in self.trees), default=25)
        p = self.places
        key = (getattr(self.ctx.tz, "key", str(self.ctx.tz)), p.ends, p.stop, p.signal, p.crossing, tuple(sorted(p.length.items())),
               bool(self.ctx.preview))                       # (a preview, of a made-up moment, has its own)
        if key not in STREETS:                               # (the street is the time's alone: a new screen reuses it)
            street = traffic.Street(self.ctx.tz, p)
            STREETS[key] = (street, people.Pavement(street))
        self.street, self.pavement = STREETS[key]
        self.ready = False
        self.held = None                                     # the street as last shown
        self.kept = {}                                       # visits seen: whether each is on show (decided once)
        self.setup_common()
        self._days = {}

    def street_places(self, signal) -> traffic.Places:
        """The street read from the drawing: its ends from the road, the line and the crossing from the signal, and
        each vehicle's length from its drawing (the built-in ones where something is missing)."""
        d = traffic.PLACES
        road = [x for x, _ in self.road] or list(d.ends)
        ends = (min(road), max(road))
        sx = [x for x, _ in signal]
        stop, far, crossing = (min(sx) - 5, max(sx), (min(sx) - 1, max(sx) + 1)) if sx else (d.stop, d.signal, d.crossing)
        length = {k: a.frame(0).width if (a := self.critters.get(name)) else d.length[k] for k, name in VEHICLES.items()}
        return traffic.Places(ends, stop, far, crossing, length)

    def ledge(self, perch) -> tuple:
        """(left, right, y) of the stretch of roof under ``perch`` a pigeon can stand on: roof below, and nothing
        built in the four rows a pigeon fills."""
        x0, y = perch
        def free(x):
            return (x, y + 1) in self.build and not any((x, y - k) in self.build for k in range(4))
        left = right = x0
        while free(left - 1):
            left -= 1
        while free(right + 1):
            right += 1
        return (left, right, y) if free(x0) else (x0, x0, y)

    def seen(self, x: int, y: int) -> bool:
        """Whether a vehicle's pixel at (x, y) shows: on the road between the street's ends, above it only in front of
        the buildings."""
        lo, hi = self.places.ends if y >= H - 2 else self.back
        return lo <= x <= hi and 0 <= y < H

    # -- the windows' evening, worked out once a day ------------------------------------------------------
    def day(self, today: dt.date, rise: float, set_: float, dull: bool) -> dict:
        key = (today, dull)
        if key in self._days:
            return self._days[key]
        homes = {}
        for (x, y) in self.homes:
            u = [unit("window", today, x, y, k) for k in range(6)]
            on = set_ - 1800 + 5400 * u[0] - (1200 if dull else 0)
            off = 22 * 3600 + 3.5 * 3600 * u[1]
            morning = (6 * 3600 + 5400 * u[3], min(rise + 900, 8.5 * 3600)) if u[2] < 0.4 and rise > 6.5 * 3600 else None
            colour = WARM if u[4] < 0.65 or (x, y) in self.plain else AMBER if u[4] < 0.9 else TV
            homes[(x, y)] = (on, off, u[5] < 0.05, morning, colour)
        work = today.weekday() < 5 and not is_holiday(today)
        top = min((y for _, y in self.offices), default=5)
        span = max(1, max((y for _, y in self.offices), default=27) - top)
        offices = {}
        if work:
            for (x, y) in self.offices:
                u = unit("office", today, x, y)
                offices[(x, y)] = (7.5 * 3600 + 2700 * u, 18 * 3600 + 3000 * (y - top) / span + 540 * u,   # top floors first
                                   rise + 1200 + 1200 * unit("office off", today, x, y))       # off over 20 min at sunrise
        f = season_time(today, self.hemisphere())
        out = {"homes": homes, "offices": offices, "festive": festive(today), "trees": self.tree_colours(f),
               "season": season_name(f), "f": f, "rise": rise, "set": set_}
        if len(self._days) > 6:
            self._days.clear()
        self._days[key] = out
        return out

    def tree_colours(self, f: float) -> dict:
        """The street trees' crowns at season time ``f``: fresh, green, turning, bare twigs."""
        out = {}
        tones = sorted({c for c in self.trees.values() if c != TRUNK}, key=sum, reverse=True)
        for (x, y), c in self.trees.items():
            if c == TRUNK or c not in tones:
                out[(x, y)] = c
                continue
            t = min(2, tones.index(c))
            u = unit("leaf", x, y)
            if f < 0.08 + 0.05 * u or f >= 0.75:                        # bare: twigs, enough to see the crown's shape
                if u < 0.6:
                    out[(x, y)] = TRUNK
            elif f < 0.16:
                out[(x, y)] = mix((190, 236, 130), c, (f - 0.08) / 0.08)
            elif f < 0.52:
                out[(x, y)] = c
            elif f < 0.62 + 0.08 * u:
                out[(x, y)] = mix(c, AUTUMN[t], (f - 0.52) / 0.1)
            elif f < 0.68 + 0.07 * u:
                out[(x, y)] = AUTUMN[t]
        return out

    # -- drawing ---------------------------------------------------------------------------------------
    def render(self, now):
        s = self.settings
        w = sky.now(self.ctx.home) if s["weather"] else sky.CALM
        night, dusky = self.light(now)
        rise, set_ = self.sun(now)
        epoch = now.timestamp()                                       # the street runs on the epoch's seconds
        t = epoch % 86400
        secs = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6   # the windows on local time
        dull = w.kind in ("cloudy", "rain", "storm", "fog")
        d = self.day(now.date(), rise, set_, dull)
        before = now - dt.timedelta(days=1)
        y = self.day(before.date(), *self.sun(before), dull)          # (yesterday's evening runs on past midnight)
        scene = Image.new("RGB", (W, H))
        px = scene.load()
        for (x, y_), c in self.build.items():
            px[x, y_] = c
        for p, c in {**self.homes, **self.offices}.items():
            px[p] = c
        if w.kind == "snow":
            self.snow_on(px, self.roofs)
        elif w.frost:
            self.frost_on(px, self.roofs, FROST, 1.0)
        pavement = H - 2
        for (x, y_), c in self.road.items():
            px[x, y_] = mix(c, SNOW_LYING, 0.55) if w.kind == "snow" and y_ == pavement else dim(c, 0.85) if w.wet else c
        for p, c in {**self.lamps, **self.signal}.items():
            px[p] = c
        self.draw_trees(px, d["trees"], w, t)
        here = self.visits(now, d["season"], d["f"], w)
        cars, walkers = self.street_now(epoch, w)
        for kind, x, colour in cars:
            self.vehicle(px, kind, x, colour)
        if w.kind == "fog":                                           # the upper floors fade into it
            for (x, y_) in self.build:
                if y_ < 18:
                    px[x, y_] = dim(px[x, y_], 0.45 + 0.03 * y_)
        scene, gain = self.darken(scene, night, w)
        px = scene.load()
        if 0 <= sky.strike(w, t) < 0.12:                              # lightning catches the skyline's outline
            for p in self.outline:
                px[p] = mix(px[p], FLASH, 0.8)
        self.lights(px, d, y, secs, t, night, dusky, w, cars, traffic.light(epoch))
        for x, coat in walkers:                                       # after the dimming: they stay readable
            if not any(round(v) <= x < round(v) + self.places.length[kind] for kind, v, _ in cars):   # behind a vehicle
                ends = self.places.ends
                fade = 0.4 if x in ends else 1.0                            # in and out at the street's ends
                                                                            # (a waiter, a step back, is at full)
                px[x, pavement], px[x, H - 1] = dim(people.HEAD, fade), dim(coat, fade)

        def flyers(img, ox, oy, clear):                              # on the whole panel, never near the time
            for v in here:
                self.visitor(img, v, now, t, ox, oy, clear, gain)
        return self.finish(scene, now, w, t, also_keep_out=lambda x, y_: (x, y_) in self.signal,
                           before_time=flyers if here else None)

    def street_now(self, epoch: float, w) -> tuple:
        """(vehicles, people) on the street at ``epoch``; one vehicle on its own for "See it where it's used". The
        street is worked out in order and shared by every city screen. A screen's first frame waits for it (only the
        first screen after a start, or after a long gap, has any to do); after a jump in time a frame spends at most
        WARM_UP catching up, holding the street as last shown meanwhile, so nothing pops in or vanishes."""
        if self.show_off in VEHICLES:
            kind, n = self.show_off, self.places.length[self.show_off]
            lo, hi = self.places.ends
            x = lo - n + (epoch * traffic.SPEED[kind]) % (hi - lo + n + 2)
            return [(kind, x, int(epoch // 8) % 4)], []
        self.ready = self.warm_up(epoch, w, None if self.held is None else WARM_UP)
        if self.ready:
            self.held = (self.street.vehicles(epoch, w), self.pavement.people(epoch, w))
        return self.held

    def warm_up(self, epoch: float, w, budget) -> bool:
        """Work out the street up to ``epoch`` in order (oldest first, exactly as working it out all at once would),
        within ``budget`` seconds (None: all of it); True once done."""
        deadline = None if budget is None else time.perf_counter() + budget
        street, pavement = self.street, self.pavement
        slot_v, slot_p = int(epoch // traffic.EVERY), int(epoch // people.EVERY)
        cur = street.cursor
        if cur is None or not cur[2] <= slot_v <= cur[0] + 2 * traffic.BEHIND:   # a start, or a jump in time
            first_v, first_p = slot_v - 2 * traffic.BEHIND, slot_p - people.SEEN - people.BEHIND
            street.drives.setdefault(first_v - 1, None)
            pavement.walks.setdefault(first_p - 1, None)
            cur = street.cursor = [first_v, first_p, first_v]
        to_v = int((epoch + people.LONGEST + 25) // traffic.EVERY)
        while cur[0] <= to_v:
            street.drive_of(cur[0], w)
            cur[0] += 1
            if deadline is not None and time.perf_counter() > deadline:
                return False
        while cur[1] <= slot_p:
            pavement.walk_of(cur[1], w)
            cur[1] += 1
            if deadline is not None and time.perf_counter() > deadline:
                return False
        return True

    def window_lit(self, d, y, p, secs):
        """The colour of home window ``p`` if its light is on at ``secs`` (``d`` today's plan, ``y`` yesterday's,
        whose late evenings and all-night lights run on past midnight), else None."""
        on, off, allnight, morning, colour = d["homes"][p]
        _, y_off, y_allnight, _, y_colour = y["homes"][p]
        if secs < y_off - 86400 or y_allnight and secs < d["rise"]:
            return y_colour                                  # still up from yesterday evening
        if on <= secs < off or allnight and secs >= d["set"] or morning is not None and morning[0] <= secs < morning[1]:
            return colour
        return None

    def lights(self, px, d, y, secs, t, night, dusky, w, cars, state) -> None:
        """Everything that gives light, drawn at full brightness over the (dimmed) street."""
        for i, p in enumerate(sorted(d["homes"])):
            c = self.window_lit(d, y, p, secs)
            if c is None:
                continue
            if c == TV:
                c = dim(TV, flicker(t, p))
            if (d["festive"] or secs < 2 * 3600 and y["festive"]) and p in self.festive:
                c = FESTIVE[(int(t / 2) + i) % len(FESTIVE)]           # changes every 2 s, gently
            px[p] = c
        evening = d["set"] - 1800
        for p, (start, end, morning_off) in d["offices"].items():
            if start <= secs < end and (secs < morning_off or secs >= evening):
                px[p] = OFFICE
        pavement = H - 2
        if night or dusky:
            for (x, y_) in self.lamp_heads:
                px[x, y_] = LAMP_ON
                for dx in (-1, 0, 1, 2):                                # a pool of light on the pavement
                    if (x + dx, pavement) in self.road:
                        px[x + dx, pavement] = mix(px[x + dx, pavement], POOL, 0.45 if dx in (0, 1) else 0.25)
                if w.wet and (x, H - 1) in self.road:
                    px[x, H - 1] = mix(px[x, H - 1], POOL, 0.5)        # shining on the wet road
        for name in LIGHT_ROWS[state]:
            if name in self.signal_lamps:
                px[self.signal_lamps[name]] = SIGNAL[name]
        if night or dusky:
            for kind, x, colour in cars:
                front, back = traffic.headlights(kind, x, self.places)
                yy = pavement if kind != "bus" else pavement - 1
                if self.seen(front, yy):
                    px[front, yy] = HEAD
                    if w.wet and (front, H - 1) in self.road:
                        px[front, H - 1] = mix(px[front, H - 1], HEAD, 0.5)
                if kind != "cyclist" and self.seen(back, H - 1 if kind != "bus" else pavement):
                    px[back, H - 1 if kind != "bus" else pavement] = TAIL

    def draw_trees(self, px, trees, w, t) -> None:
        gust = (0.5 + 0.5 * math.sin(t * (1.6 + 0.4 * w.wind))) * w.wind if w.wind else 0
        for (x, y), c in trees.items():
            dx = round(gust * 0.7) if y <= self.tree_top + 3 else 0   # the crown sways as one piece
            if 0 <= x + dx < W:
                px[x + dx, y] = c

    def vehicle(self, px, kind, x, colour) -> None:
        """A vehicle on the street, seen only along it: on the road between its ends, and above the road only in
        front of the buildings (it comes out from behind the end ones)."""
        if not (a := self.critters.get(VEHICLES[kind])):
            return
        fr = a.frame(colour if kind == "car" else 0 if kind == "bus" else int(x) % 2)
        x, top = round(x), H - fr.height
        src = fr.load()
        for j in range(fr.height):
            for i in range(fr.width):
                c = src[i, j]
                if c[3] and self.seen(x + i, top + j):
                    px[x + i, top + j] = c[:3]

    def shown_off(self) -> list | None:
        shown = super().shown_off()
        if shown and shown[0].who in VEHICLES:
            return []                                        # (a vehicle on show drives along the street instead)
        if shown and shown[0].who in self.SHOW_LENGTH:
            return [visits.Visit(shown[0].who, 0, self.SHOW_LENGTH[shown[0].who])]
        return shown

    def visitors(self, now, season, f, w) -> list:
        if len(self.kept) > 200:                             # (forget earlier days' visits, never today's)
            for key in [k for k in self.kept if k[1] < now.date() - dt.timedelta(days=1)]:
                del self.kept[key]
        return wildlife.visitors(now, season, f, lambda s: self.light_at(now, s), w, self.kept)

    def visitor(self, img, visit, now, t, ox, oy, clear, gain) -> None:
        """Draw ``visit`` on the panel ``img`` (the scene at ``ox``, ``oy``, with ``oy`` rows of sky over it), never
        where ``clear(x, y)`` (the time and the 2 px round it); dimmed by ``gain`` like the scene, but the plane's
        lights."""
        k = self.visit_progress(visit, now, t)
        if k is None:
            return
        above = oy
        def put(name, x, y, picture, flip=False, clip=None, fade=False, off=(), lamp=False):
            if not (a := self.critters.get(name)):
                return
            fr = a.frame(picture).convert("RGBA")
            if flip:
                fr = fr.transpose(Image.FLIP_LEFT_RIGHT)
            x, y = int(round(x)), int(round(y))
            if clip:                                      # only between the end buildings
                a_, b_ = max(0, clip[0] - x), min(fr.width, clip[1] + 1 - x)
                if a_ >= b_:
                    return
                fr, x = fr.crop((a_, 0, b_, fr.height)), x + a_
            src = fr.load()
            for i in range(fr.width):
                edge = min(x + i - self.back[0], self.back[1] - x - i)
                k_ = (edge + 1) / 3 if fade and edge < 2 else 1.0      # coming into sight at the scene's edges: dim
                k_ *= 1.0 if lamp else gain
                for j in range(fr.height):
                    r, g, b, al = src[i, j]
                    if (x + i, y + j) in off:
                        al = 0
                    src[i, j] = (int(r * k_), int(g * k_), int(b * k_), al)
            self.paste_clear(img, fr, x + ox, y + oy, clear)
        if visit.who == "pigeons":
            for x, y, pic, right in wildlife.pigeons(visit, k, t, self.ledges, above):
                put("city_pigeon", x - 2, y - 3, pic, not right, off=self.build)
        elif visit.who == "gull":
            x, y, pic, right = wildlife.gull(visit, k, t, above)
            put("city_gull", x, y, pic, not right, self.back, True, self.build)
        elif visit.who == "plane":
            x, y = wildlife.plane(visit, k, above)
            put("city_plane", x, y, 0 if (t % 1.0) < 0.15 else 1, False, self.back, True, self.over_roofs, lamp=True)
        elif visit.who == "bats":
            for x, y, pic in wildlife.bats(visit, k, t, above, self.bat_sky):
                put("seasonal_bat", x, y, pic, off=self.build)
