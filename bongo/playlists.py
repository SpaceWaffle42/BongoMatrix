"""Playlists by time of day, and days for each screen (Settings > Schedules; design: mockups-20nov.md, build-20nov.md).

Two switches, both off by default (off, the Matrix plays as it always has)::

    "schedules": {"playlists": false, "days": false, "keep": "main"}
    "playlists": [{"id": "evening", "name": "Evening", "days": ["fri", "sat"], "from": "17:00", "to": "23:00"}, ...]   (from == to: all day)
    "play_now":  {"playlist": "evening", "until": "2026-12-03T17:00:00+00:00"}     (or left out)

and on each screen of the one shared playlist::

    {"module": "clock", ..., "times": [...], "days": ["sun"], "playlists": ["main", "evening"]}

- There is one set of screens. Each is ticked into one or more playlists (``playlists`` on the screen; left out it is
  in Main only, which is every screen of a Matrix that never switched this on). A playlist plays its screens in the
  shared order. A tick into a playlist that doesn't exist doesn't count; a screen left with none is in Main.
- ``playlists`` on: what plays is chosen each time a screen's turn ends (as times of day are), in this order: the
  sleep hours (bongo/schedule.py, the player); else the playlist whose days and hours are now, the more specific one
  winning an overlap (fewer minutes in its week; a tie goes to the one further left); else Main. If the one chosen has
  nothing that plays at this moment (every screen's days or times are off), Main plays instead.
- ``playlists`` off: one playlist all day: ``keep`` (Main unless another was picked when it was switched off). The
  other playlists and their days and hours are kept for when it's switched back on.
- "Play Evening now" (``play_now``) plays that playlist until the next scheduled change (the next moment the
  playlist chosen by the days and hours is a different one), saved in the config so it survives a restart. The
  sleep hours still win over it.
- ``days`` on: a screen's ``days`` count beside its times of day (Timing > When it plays); a time past midnight counts
  from the day it starts, as an Announcement's "Only on these days" does. Off: the days are kept but ignored, and the
  times of day work exactly as before.

Nothing here may stop the panel: ``Plan.from_config`` never raises (a playlist it can't read is left out, said once
in the log), and the player plays Main if asking which playlist is on fails (bongo/player.py).
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")   # as Announcements say them; Monday is 0, as date.weekday()
MAIN = "main"
MOST_PLAYLISTS = 8      # besides Main
MOST_NAME = 24          # characters in a playlist's name
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,23}")
_CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
DAY = 1440
_said: set = set()      # problems already in the log (a config is read again every save, and the player asks often)


def say_once(key, message, *args, exc_info=False) -> None:
    if key in _said:
        return
    if len(_said) > 100:
        _said.clear()
    _said.add(key)
    log.error(message, *args, exc_info=exc_info)


def minutes(clock: str) -> int:
    hours, mins = clock.split(":")
    return int(hours) * 60 + int(mins)


def day_ok(days, weekday: int) -> bool:
    """Whether ``weekday`` (0 Monday) is one of ``days`` (none, or all seven: every day)."""
    return not days or DAYS[weekday % 7] in days


def covers(days, start: str, end: str, now: dt.datetime) -> bool:
    """Whether ``now`` is inside ``start``-``end`` (past midnight when start is after end; start == end: all day) on one of
    ``days``. A time past midnight counts from the day it starts: Friday 22:00-02:00 is on at 01:00 on Saturday."""
    t = now.time().replace(tzinfo=None)
    a, b = dt.time.fromisoformat(start), dt.time.fromisoformat(end)
    if a == b:
        inside, today = True, True
    elif a < b:
        inside, today = a <= t < b, True
    else:
        inside, today = t >= a or t < b, t >= a
    return inside and day_ok(days, now.weekday() if today else now.weekday() - 1)


def week_minutes(days, start: str, end: str) -> int:
    """How much of the week a window covers: the measure of "more specific" (fewer minutes wins an overlap)."""
    length = (minutes(end) - minutes(start)) % DAY or DAY
    return length * (len(set(days)) if days else 7)


def in_playlist(entry, playlist: str, known=None) -> bool:
    """Whether a screen (an Entry or its dict) is ticked into ``playlist``: left out, it is in Main only. ``known``: the
    playlists there are; a tick into any other (deleted, or from another Matrix's backup) doesn't count, and a screen
    left with none is in Main."""
    ticked = entry.get("playlists") if isinstance(entry, dict) else getattr(entry, "playlists", None)
    ticked = [p for p in (ticked or ()) if known is None or p in known]
    return playlist in (ticked or (MAIN,))


@dataclass(frozen=True)
class Playlist:
    id: str
    name: str
    days: tuple
    start: str
    end: str

    def covers(self, now: dt.datetime) -> bool:
        return covers(self.days, self.start, self.end, now)

    @property
    def week(self) -> int:
        return week_minutes(self.days, self.start, self.end)


def _same_kind(a: dt.datetime, b: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """Two moments made comparable: a naive one is the Pi's own local time (as bongo.live.sleep_left)."""
    if (a.tzinfo is None) != (b.tzinfo is None):
        return a.astimezone(), b.astimezone()
    return a, b


@dataclass
class Plan:
    on: bool = False                  # Playlists by time of day
    days_on: bool = False             # Days for each screen
    keep: str = MAIN                  # the one playlist played all day while ``on`` is off
    lists: tuple = ()                 # the playlists besides Main, in the order they are shown (left to right)
    play_now: tuple | None = None     # (playlist id, until: an aware moment): "Play Evening now"
    names: dict = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict) -> "Plan":
        """Never raises: whatever can't be read is left out (and said once), so the panel always has something to play."""
        try:
            return cls._from(config)
        except Exception:   # noqa: BLE001 - a hand edit can hold anything
            say_once(("plan",), "schedules: couldn't read the playlists by time of day; playing Main", exc_info=True)
            return cls()

    @classmethod
    def _from(cls, config: dict) -> "Plan":
        switches = config.get("schedules") if isinstance(config.get("schedules"), dict) else {}
        lists, seen = [], {MAIN}
        raw = config.get("playlists") if isinstance(config.get("playlists"), list) else []
        for i, p in enumerate(raw):
            if playlist_problems(f"playlists[{i}]", p) or p["id"] in seen:
                say_once(("playlist", repr(p)[:200]), "schedules: playlists[%d] can't be read; it is left out", i)
                continue
            seen.add(p["id"])
            lists.append(Playlist(p["id"], p["name"], tuple(p.get("days") or ()), p["from"], p["to"]))
        keep = switches.get("keep", MAIN)
        play_now = None
        wanted = config.get("play_now")
        if isinstance(wanted, dict) and wanted.get("playlist") in seen:
            try:
                until = dt.datetime.fromisoformat(wanted["until"])
                if until.tzinfo is not None:
                    play_now = (wanted["playlist"], until)
            except (TypeError, ValueError, KeyError):
                pass
        names = {MAIN: "Main", **{p.id: p.name for p in lists}}
        return cls(on=switches.get("playlists") is True, days_on=switches.get("days") is True,
                   keep=keep if keep in seen else MAIN, lists=tuple(lists), play_now=play_now, names=names)

    @property
    def ids(self) -> set:
        return {MAIN, *(p.id for p in self.lists)}

    def holds(self, entry, playlist: str) -> bool:
        """Whether ``entry`` plays in ``playlist``: ticks into playlists that don't exist are left out (none left: Main)."""
        return in_playlist(entry, playlist, self.ids)

    def scheduled(self, now: dt.datetime) -> str:
        """The playlist the days and hours choose at ``now`` (sleep aside): the most specific one that is on (a tie: the
        one further left), else Main. With Playlists by time of day off: the one kept on all day."""
        if not self.on:
            return self.keep
        on = [(p.week, k, p.id) for k, p in enumerate(self.lists) if p.covers(now)]
        return min(on)[2] if on else MAIN

    def by_hand(self, now: dt.datetime) -> str | None:
        """The playlist "Play ... now" is playing at ``now`` (None: none, or it has ended)."""
        if not (self.on and self.play_now) or self.play_now[0] not in self.ids:
            return None
        until, at = _same_kind(self.play_now[1], now)
        return self.play_now[0] if at < until else None

    def wanted(self, now: dt.datetime) -> str:
        """The playlist that should play at ``now``: "Play ... now" while it lasts, else the scheduled one."""
        return self.by_hand(now) or self.scheduled(now)

    def next_change(self, now: dt.datetime, horizon_days: int = 8) -> dt.datetime | None:
        """The next moment after ``now`` the days and hours choose another playlist (None: never in the next week),
        in ``now``'s own zone. Only a playlist's start or end can change it, so only those are looked at."""
        if not self.on or not self.lists:
            return None
        was = self.scheduled(now)
        # (and midnight: a playlist on some days all day, From the same as Until, starts and ends then)
        marks = sorted({dt.time(0, 0)} | {dt.time.fromisoformat(t) for p in self.lists for t in (p.start, p.end)})
        for offset in range(horizon_days + 1):
            day = now.date() + dt.timedelta(days=offset)
            for mark in marks:
                when = dt.datetime.combine(day, mark, tzinfo=now.tzinfo)
                if when > now and self.scheduled(when) != was:
                    return when
        return None

    def pick(self, now: dt.datetime, playable) -> dict:
        """What plays at ``now``: ``playable(id)`` says whether a playlist has anything that plays then. Returns
        {"playlist": the one playing, "wanted": the one chosen, "fell_back": Main plays as it has nothing,
        "by_hand": chosen by "Play ... now"}."""
        hand = self.by_hand(now)
        wanted = hand or self.scheduled(now)
        fell = wanted != MAIN and not playable(wanted)
        return {"playlist": MAIN if fell else wanted, "wanted": wanted, "fell_back": fell, "by_hand": hand is not None}


# -- checking a config (bongo/config.py validate) --------------------------------------------------------------
def _days_problem(days) -> str | None:
    if not isinstance(days, list) or len(days) > 7 or len(set(map(str, days))) != len(days) or not all(d in DAYS for d in days):
        return f"days must be a list of different days from {', '.join(DAYS)} (none: every day)"
    return None


def playlist_problems(where: str, raw) -> list[str]:
    """Problems with one playlist besides Main."""
    if not isinstance(raw, dict):
        return [f"{where}: must be an object"]
    if unknown := set(raw) - {"id", "name", "days", "from", "to"}:
        return [f"{where}: unknown keys {sorted(unknown)}"]
    problems = []
    if not (isinstance(raw.get("id"), str) and ID.fullmatch(raw["id"])) or raw.get("id") == MAIN:
        problems.append(f"{where}.id: a short name of lower-case letters, digits, - and _ (not \"main\")")
    name = raw.get("name")
    if not (isinstance(name, str) and name.strip() and len(name) <= MOST_NAME and name.isprintable()):
        problems.append(f"{where}.name: a name of 1 to {MOST_NAME} characters")
    if "days" in raw and (problem := _days_problem(raw["days"])):
        problems.append(f"{where}.{problem}")
    for key in ("from", "to"):
        if not (isinstance(raw.get(key), str) and _CLOCK.fullmatch(raw[key])):
            problems.append(f"{where}.{key}: use a time like 17:00")
    return problems   # (From the same as Until: all day, on its days)


def entry_problem(raw: dict) -> str | None:
    """What's wrong with a screen's ``days`` or ``playlists`` (None: nothing). A playlist id no playlist has is not a
    problem: that playlist was deleted, or the screen came from another Matrix's backup; it is simply in Main then."""
    if "days" in raw and (problem := _days_problem(raw["days"])):
        return problem
    ticked = raw.get("playlists")
    if "playlists" in raw and not (isinstance(ticked, list) and 1 <= len(ticked) <= MOST_PLAYLISTS + 1
                                   and all(isinstance(p, str) and ID.fullmatch(p) for p in ticked) and len(set(ticked)) == len(ticked)):
        return f"playlists must be a list of 1 to {MOST_PLAYLISTS + 1} playlist ids, like [\"main\", \"evening\"]"
    return None


def problems(config: dict) -> list[str]:
    """Problems with the Schedules switches, the playlists and "Play ... now"."""
    out = []
    switches = config.get("schedules", {})
    if not isinstance(switches, dict) or set(switches) - {"playlists", "days", "keep"} \
            or not all(isinstance(switches.get(k, False), bool) for k in ("playlists", "days")):
        out.append('schedules: {"playlists": true or false, "days": true or false, "keep": a playlist id}')
        switches = {}
    lists = config.get("playlists", [])
    if not isinstance(lists, list):
        return out + ["playlists: must be a list"]
    if len(lists) > MOST_PLAYLISTS:
        out.append(f"playlists: at most {MOST_PLAYLISTS} besides Main")
    ids, names = {MAIN}, {"main"}
    for i, raw in enumerate(lists):
        found = playlist_problems(f"playlists[{i}]", raw)
        out += found
        if not found:
            if raw["id"] in ids:
                out.append(f"playlists[{i}].id: another playlist has the id {raw['id']!r}")
            if raw["name"].strip().lower() in names:
                out.append(f"playlists[{i}].name: another playlist is called {raw['name'].strip()!r}")
            ids.add(raw["id"])
            names.add(raw["name"].strip().lower())
    # (a playlist kept on, or played now, that has since been deleted is no problem: Main plays instead)
    keep = switches.get("keep", MAIN)
    if not (isinstance(keep, str) and ID.fullmatch(keep)):
        out.append("schedules.keep: a playlist id")
    wanted = config.get("play_now")
    if wanted is not None:
        ok = isinstance(wanted, dict) and set(wanted) == {"playlist", "until"} \
            and isinstance(wanted["playlist"], str) and ID.fullmatch(wanted["playlist"]) is not None
        try:
            ok = ok and dt.datetime.fromisoformat(wanted["until"]).tzinfo is not None
        except (TypeError, ValueError):
            ok = False
        if not ok:
            out.append('play_now: {"playlist": a playlist id, "until": a time with its zone}, or left out')
    return out
