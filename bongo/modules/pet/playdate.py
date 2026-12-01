"""Playdates on the panel (bongo/playdates.py says how a visit is arranged; the host Matrix draws everything).

The host's Pet screens draw up to three pets in the host's own room and decor: the host at the front, the visitors on
the middle and back floor rows, smaller further back (scenes.Stage depth). Each pet is an ordinary scenes.Script (so
walks keep each kind's gait, depth strides, outfits and mouth pieces as the art has them), and the scripts are kept in
step. v1 plays, in turn (council 24 Nov):

- **say hello**: each visitor in turn walks up nose to nose with the host and a heart pops up between them;
- **chase**: two pets (three in a large room, each on its own row) run in a line across the room's whole floor and
  back; in a small or medium room the third sits and watches from the back row;
- **nap together**: the host curls up in its bed, the visitors lie down near it.

Pets never overlap (the review's 2 px rule, 30 Nov): in every frame, every two pets are GAP px apart, or one is going
past the other on a floor row ROW_SEP or more away; two pets standing still are always GAP apart. Every round is
checked as it is planned, frame by frame, and anything that would break the rule is planned another way: pets move
one at a time or round by another row, the other visitor steps aside, or (a small room with three pets) waits
outside the door a moment; failing all of that, that part is left out of the round. A pass is counted whole: two
pets apart for less than BREAK_MS between two passes are one pass, and a plan made afresh (someone arriving, waving,
going home) starts only once every two pets have been apart BREAK_MS, never part-way through a pass (``_calm``).

Visitors come in and go out by the door (the Door, at the right end of the clear floor on a front or middle row,
never behind furniture): a pet in the doorway shows only inside the opening. In its last minute a visitor waves
goodbye (up on its hind legs with the Wave marks). Nobody perches in v1 (so a pet that can't climb never does), toys
stay still (nobody plays with them in v1), and in a room bigger than the screen the pet module's Camera frames the
group, or the host when the group is wider than the screen.

Planning never holds a frame up (final review, 30 Nov): a change of who's here plays from LEAD_MS after it's seen,
and the next round is begun AHEAD_MS before this one ends; either is worked out SLICE_MS a frame (Job) while the
plan already made plays on, and only a plan that's due and still unfinished is finished there and then.

The visiting pet's own home shows empty with the Sign on the wall (and now and then a banner saying where it is);
when it comes home it walks in at the door and waves. The Sign, the Heart, the Wave marks and the Door are drawn in
the Animator (``resources/animator/pet_playdate.json``).
"""
from __future__ import annotations

import bisect
import itertools
import math
import threading
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache

from PIL import Image, ImageDraw

from .art import W, H, at_size, load
from .scenes import LYING, STANCE, Script, ball_home

GAP = 2                       # px kept between pets (council)
ZZZ = (200, 210, 255)
HEART_MS = 1700
HOME_MS = 9000                # how long the homecoming lasts once the pet is back
LEAVE_MOST = 25000            # ms a visitor going home may wait for a clear way to the door before it just goes
EXIT_AHEAD = 40000            # ms ahead a visitor going home may be planned to set off (when the round in hand ends)
PASS_MS = 2500                # the longest one pet may take going past another (behind or in front of it)
BREAK_MS = 300                # two pets apart for less than this between two passes: it's one pass (counted whole)
WORK = 400                     # ways tried in one round of play before the rest are left out (planning stays quick)
DOOR_POST = 3                 # the Door's posts (px at full size): a pet in the doorway shows only between them
EXTRA_DEPTH = 0.6             # of a tall screen's rows over 32: how much further up the floor the middle and back pets go
SPEED = 2.0                   # the chase's pace (times the walk)
NATURAL_LEFT = set(LYING) | {"sleep1_l", "sleep2_l", "sleep3_l"}   # poses drawn facing left; the rest face right
SLICE_MS = 15                 # planning done in one frame at most (a frame is 50 ms at 20 fps): the rest in the next ones
AHEAD_MS = 3000               # the next round is begun this long before this one ends (a slice a frame till it's done)
LEAD_MS = 1500                # a change of who's here plays from this long after it's seen (planned meanwhile, a slice a frame)
ABANDONED_S = 60              # a plan nobody has come back to in this long is given up


class _Cancelled(BaseException):
    """(A plan given up part-way: it unwinds its worker.)"""


class Job:
    """A plan worked out a slice at a time between frames, so no frame waits long for it. It runs in a thread of its
    own that only ever runs while the frame waits for it (the two hand over and never run at once), stopping at the
    next ``pause`` once its slice is used up. ``step``: one more slice; ``finish``: to the end; ``cancel``: given up
    (the caller puts back what it had changed). An error in the plan comes out of ``step`` or ``finish``."""

    def __init__(self, work, at: float, kind: str, snap):
        self.at, self.kind, self.snap = at, kind, snap     # (when its plan starts: it must be done by then)
        self.done = self.cancelled = False
        self.error = None
        self.slices = 0
        self._work = work
        self._go, self._back = threading.Semaphore(0), threading.Semaphore(0)
        self._until = 0.0
        self._thread = None

    def _main(self):
        try:
            self._wait()
            self._work()
        except _Cancelled:
            self.cancelled = True
        except BaseException as error:  # noqa: BLE001 - handed to the frame, which raises it
            self.error = error
        finally:
            self.done = True
            self._back.release()

    def _wait(self):
        if not self._go.acquire(timeout=ABANDONED_S):
            self.cancelled = True                          # (nobody came back for it)
        if self.cancelled:
            raise _Cancelled

    def pause(self) -> None:
        """(In the plan) hand back to the frame if this slice is used up, and carry on when given the next."""
        if threading.current_thread() is self._thread and time.perf_counter() >= self._until:
            self._back.release()
            self._wait()

    def step(self, ms: float | None = None) -> bool:
        """Let it run for up to ``ms`` (SLICE_MS; from where it stopped): True once it's done."""
        if not self.done:
            self._until = time.perf_counter() + (SLICE_MS if ms is None else ms) / 1000
            self.slices += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._main, name="playdate plan", daemon=True)
                self._thread.start()
            self._go.release()
            self._back.acquire()
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return self.done

    def finish(self) -> bool:
        return self.step(float("inf"))

    def cancel(self) -> None:
        if self.done:
            return
        if self._thread is None:
            self.done = self.cancelled = True
            return
        self.cancelled = True
        self._go.release()
        self._back.acquire()


@lru_cache(maxsize=1)
def pieces() -> dict:
    """The Animator's pieces, cropped: sign, heart, wave (two frames), door."""
    from bongo import sprites
    s = sprites.load("pet_playdate")
    out = {}
    for name, key, frame in (("Sign", "sign", 0), ("Heart", "heart", 0), ("Wave", "wave0", 0), ("Wave", "wave1", 1),
                             ("Door", "door", 0)):
        img = s.layer(name, frame)
        out[key] = img.crop(img.getbbox()) if img is not None and img.getbbox() else Image.new("RGBA", (1, 1))
    return out


@lru_cache(maxsize=24)
def guest_art(kind: str, coat: str, outfit: tuple):
    return load(kind, coat, outfit)


@dataclass
class Mover(Script):
    """A Script that also remembers which way the pet faces in each shot (the still poses are drawn facing right, or
    left for lying down: ``face`` turns them round)."""
    face: int = 1
    faces: list = field(default_factory=list)

    def shot(self, tag, i, ms):
        super().shot(tag, i, ms)
        self.faces.append(self.face)

    @property
    def facing(self) -> int:
        """The way it faces in its last shot (the scene it came from, before it has any of its own)."""
        return self.faces[-1] if self.faces else self.face

    def walk_to(self, x, y, speed=1.0, stride_mult=1.0):
        dx = x - self.cat[0]
        if abs(dx) > 0.5:
            self.face = 1 if dx > 0 else -1
        super().walk_to(x, y, speed, stride_mult)


def flipped(tag: str, face: int) -> bool:
    if tag.startswith("walk"):
        return False                                  # the walks have their own left and right
    return face != (-1 if tag in NATURAL_LEFT else 1)


@dataclass
class Actor:
    key: str                  # "host", or the visiting Matrix's id
    art: object
    host: bool = False
    shots: list = field(default_factory=list)     # (start ms, Shot, face)
    leaving: bool = False

    def at(self, t: float):
        """(Shot, face) at clock ``t`` (its last one after its script ends)."""
        k = bisect.bisect_right([s[0] for s in self.shots], t) - 1
        _, shot, face = self.shots[max(0, k)]
        return shot, face

    @property
    def end(self) -> float:
        return self.shots[-1][0] + self.shots[-1][1].ms if self.shots else 0.0


class Floor:
    """Where pets may stand in the host's room: its size, front row, the highest floor row, and what's in the way."""

    def __init__(self, stage, room=None, patch: int = W):
        self.stage, self.room = stage, room
        self.w, self.h = stage.w, stage.h
        self._blocked: dict = {}
        if room is not None and hasattr(room, "blocked"):
            self.top = room.floor_top + 2
            # the stage patch: the screen-wide stretch of the room with the most clear floor near its front (by the
            # bed and bowl; the furniture's layout decides), and its front row: the lowest with clear floor in it
            span = min(patch, self.w)

            def free(x0, y):
                return sum(1 for x in range(x0 + 4, x0 + span - 4) if not self.blocked(x, y))
            rows = range(self.h - 3, self.top, -1)
            starts = range(0, self.w - span + 1, 4)
            self.front = next((y for y in rows if max(free(x0, y) for x0 in starts) >= span // 3), self.h - 3)
            self.x0 = max(range(0, self.w - span + 1, 4),
                          key=lambda x0: (sum(free(x0, y) for y in range(self.front - 12, self.front + 1, 2)), -x0))
        else:
            self.top, self.front = 19, 29                 # the front floor every home and small place has
        self.x0 = getattr(self, "x0", 0)

    def blocked(self, x, y) -> bool:
        key = (x, y)                                       # (asked thousands of times a plan: the room stays put)
        got = self._blocked.get(key)
        if got is None:
            got = self._blocked[key] = self._is_blocked(x, y)
        return got

    def _is_blocked(self, x, y) -> bool:
        if self.room is not None and hasattr(self.room, "blocked"):
            return self.room.blocked(x, y) or self.room.hidden(x, y)
        if not (6 <= x <= self.w - 6 and self.top <= y <= self.front + 1):
            return True
        return y >= 25 and x >= 48                         # the floor bowl (front right, x 52-61)

    def clear(self, y, lo, hi) -> list:
        """The stretches [(a, b)] of whole columns lo..hi along row ``y`` where a pet's feet may go."""
        key = ("clear", y, lo, hi)
        got = self._blocked.get(key)
        if got is None:
            got, start = [], None
            for x in range(lo, hi + 2):
                free = x <= hi and not self.blocked(x, y)
                if free and start is None:
                    start = x
                elif not free and start is not None:
                    got.append((start, x - 1))
                    start = None
            self._blocked[key] = got
        return got

    def run(self, y) -> tuple[int, int]:
        """The longest clear stretch of floor along row ``y``."""
        best, start = (0, 0), None
        for x in range(0, self.w + 1):
            free = x < self.w and not self.blocked(x, y)
            if free and start is None:
                start = x
            elif not free and start is not None:
                if x - start > best[1] - best[0]:
                    best = (start, x - 1)
                start = None
        return best


def box(art, stage, x, y, tag, i=None, face=1) -> tuple:
    """The rows and columns a pet's pose covers with its feet at (x, y) (every frame of ``tag``, or frame ``i``):
    (left, top, right, bottom), right and bottom one past the last."""
    frames = art.animations[tag] if i is None else [art.animations[tag][i]]
    rows, small = stage.rows(art.ref_height, y), stage.scale(y) < 1
    fx, fy = math.floor(x + 0.5), math.floor(y + 0.5)
    out = None
    for f in frames:
        if small:
            f = art.at_depth(f, rows)
        bb = f.image.getbbox()
        if bb is None:
            continue
        if flipped(tag, face):
            b = (fx - (f.dx + bb[2]) + 1, fy + f.dy + bb[1], fx - (f.dx + bb[0]) + 1, fy + f.dy + bb[3])
        else:
            b = (fx + f.dx + bb[0], fy + f.dy + bb[1], fx + f.dx + bb[2], fy + f.dy + bb[3])
        out = b if out is None else (min(out[0], b[0]), min(out[1], b[1]), max(out[2], b[2]), max(out[3], b[3]))
    return out or (fx, fy, fx, fy)


def apart(a, b, gap=GAP) -> bool:
    return b[0] - a[2] >= gap or a[0] - b[2] >= gap or b[1] - a[3] >= gap or a[1] - b[3] >= gap


ROW_SEP = 5                   # floor rows apart at which one pet may pass behind another (never two standing still)


def fine(a, b) -> bool:
    """Two pets at one moment, each (box, feet row, moving): at least GAP px apart, or one going past the other on a
    floor row ROW_SEP or more away (in front of or behind it). Two pets standing still never overlap."""
    return apart(a[0], b[0]) or (abs(a[1] - b[1]) >= ROW_SEP and (a[2] or b[2]))


class Playdate:
    """The pets on the host's screen, planned ahead and drawn by the clock (ms).

    Every round is checked as it is planned (``_clash``): at every change of any pet's frame, every two pets are
    ``fine`` (GAP apart, or passing on rows ROW_SEP apart). A move or an activity that would break that is planned
    another way (the next of its ``_try`` variants: one pet at a time, round by another row, a pet stepping aside, two
    chasers instead of three...) or, if nothing works, left out this round."""

    def __init__(self, host_art, stage, room, view: tuple[int, int], pieces_of_room=(), host_key="host"):
        self.stage, self.floor = stage, Floor(stage, room, min(view[0], stage.w))
        self.view = view                                   # the screen (the safe area): width, height
        self.vw = min(view[0], stage.w)                    # the stage patch: as wide as the screen, at the front left
        extra = round((min(view[1], stage.h) - H) * EXTRA_DEPTH) if min(view[1], stage.h) > H else 0
        f = self.floor.front
        span = f - self.floor.top                          # (a short floor: the rows keep their share of it, so the
        #                                                    back pet never ends up on the floor's very back edge)
        self.rows = [f, max(self.floor.top, f - min(2 + round(extra / 2), round(span * 0.35))),
                     max(self.floor.top, f - min(8 + extra, round(span * 0.7)))]
        self.room_pieces = pieces_of_room
        self.actors: dict[str, Actor] = {host_key: Actor(host_key, host_art, host=True)}
        self.fx: list = []                                 # (kind, start, end, data)
        self.cycle = 0
        self.marks: list = []                              # (activity, start ms, end ms) as planned
        self.crowded = False                               # (tests) a placement that couldn't keep GAP
        self.forced = 0                                    # (tests) moves made although nothing kept them apart
        self.until = 0.0
        self.since = 0.0                                   # when the plan was last made afresh
        self._bb: dict = {}
        self._runs: dict = {}
        self.log: list = []                                # (tests) moves made although nothing kept them apart
        self._depth = 0
        self._work = 0
        self._strict: set = set()                          # pets nobody may pass, even a row away (a chase's watcher)
        self.retry_at = None                               # when to try again to see a visitor out (styles replans)
        self.asked_out: dict = {}                          # visitor -> when it was first meant to go
        self._no_way: set = set()                          # where everyone was at moments with no way out found
        self.job: Job | None = None                        # a plan being worked out a slice a frame (keep_up)
        self.hurried = 0                                   # (tests) frames that had to wait for the rest of a plan
        self.door = self._door()

    # -- the door (visitors come and go by it; the pet coming home walks in through it) ----------------------------
    def _door(self) -> dict:
        """The door at the right end of the clear floor on a front or middle row (never the back row, never behind
        furniture): its row, the last clear column, the opening's left and right edges and its picture (drawn in
        the Animator, sized for the row's depth)."""
        back = max(self.floor.top, min(self.rows[1], self.rows[0] - 3) - 2)
        rows = range(self.rows[0], back - 1, -1)
        row = max(rows, key=lambda r: (self.run(r)[1], r))
        last = self.run(row)[1]
        art = pieces()["door"]
        s = self.stage.scale(row)
        pic = at_size(art, max(6, round(art.height * s)), {}) if s < 1 else art
        post = max(1, round(DOOR_POST * pic.width / art.width))
        left = last + 1                                     # the left post just past the last clear column
        top = row + 1 - pic.height
        return {"row": row, "x": last, "left": left, "top": top, "pic": pic, "o_left": left + post,
                "o_right": left + pic.width - post}

    def outside(self, art) -> float:
        """Where a pet starts (or ends) behind the door: just out of sight past the opening."""
        b = box(art, self.stage, 0, self.door["row"], "walk_left")
        return self.door["o_right"] - b[0] + 1

    def run(self, y) -> tuple:
        if y not in self._runs:
            self._runs[y] = self.floor.run(y)
        return self._runs[y]

    # -- what each pet covers ---------------------------------------------------------------------------------------
    def pose(self, art, shot, face) -> tuple:
        """The box ``shot``'s frame covers (left, top, right, bottom, right and bottom one past)."""
        y = shot.cat[1]
        small = self.stage.scale(y) < 1
        rows = self.stage.rows(art.ref_height, y) if small else 0
        flip = flipped(shot.tag, face)
        key = (id(art), shot.tag, shot.index, rows, flip)
        rel = self._bb.get(key)
        fy = math.floor(y + 0.5)
        if rel is None:
            b = box(art, self.stage, 0, y, shot.tag, shot.index, face)
            rel = self._bb[key] = (b[0], b[1] - fy, b[2], b[3] - fy)
        fx = math.floor(shot.cat[0] + 0.5)
        return (fx + rel[0], fy + rel[1], fx + rel[2], fy + rel[3])

    def seen(self, key, m: Mover) -> tuple | None:
        """``state`` of where mover ``m`` stands now (None: out of sight, or nowhere yet)."""
        return None if m.last is None else self.state(key, m.last, m.facing)

    def state(self, key, shot, face) -> tuple | None:
        """(box, feet row, moving) of what shows of a pet (in the doorway: only what's inside the opening; out of
        sight behind the door: None)."""
        b = self.pose(self.actors[key].art, shot, face)
        if math.floor(shot.cat[0] + 0.5) > self.door["o_left"] - 1:
            if b[0] >= self.door["o_right"]:
                return None
            b = (b[0], b[1], min(b[2], self.door["o_right"]), b[3])
        return b, shot.cat[1], shot.moving != 0

    def states(self, t: float) -> dict:
        """(tests) key -> (box, row, moving) for every pet in the room at clock ``t`` (one walking out too, until it's
        through the door)."""
        out = {}
        for k, a in self.actors.items():
            if a.shots and not (a.leaving and t > a.end) and t >= a.shots[0][0]:
                shot, face = a.at(t)
                got = self.state(k, shot, face)
                if got is not None:
                    out[k] = got
        return out

    def _clash(self, movers: dict, e0: float = 0.0):
        """The first moment from ``e0`` (ms into the plan) when two pets aren't ``fine``: (ms, key, key), or None."""
        lines = {}
        for k, m in movers.items():
            starts, at = [], 0.0
            for s in m.shots:
                starts.append(at)
                at += s.ms
            lines[k] = (starts, m.shots, m.faces)
        times = sorted({x for st, _, _ in lines.values() for x in st if x >= e0 - 1e-6} | {e0})
        began: dict = {}                                   # pair -> when its pass began (passes are short)
        free: dict = {}                                    # pair -> when its last pass ended (apart since)
        for n, t in enumerate(times):
            if n % 64 == 63:
                self._pause()
            now = {}
            for k, (st, shots, faces) in lines.items():
                i = bisect.bisect_right(st, t + 1e-6) - 1
                got = self.state(k, shots[i], faces[i]) if i >= 0 else None
                if got is not None:
                    now[k] = got
            for a, b in itertools.combinations(now, 2):
                if apart(now[a][0], now[b][0]):
                    if (a, b) in began and (a, b) not in free:
                        if t - began[(a, b)] > PASS_MS:    # (the pass just over: it took too long)
                            return t, a, b, now[a], now[b]
                        free[(a, b)] = t
                    continue
                if (a, b) in free and t - free.pop((a, b)) >= BREAK_MS:
                    began.pop((a, b), None)                # (apart long enough since the last: a new pass)
                since = began.setdefault((a, b), t)
                if not fine(now[a], now[b]) or a in self._strict or b in self._strict or t - since > PASS_MS:
                    return t, a, b, now[a], now[b]
        end = {}                                           # and where they all end up, standing still there
        for k, (st, shots, faces) in lines.items():
            got = self.state(k, shots[-1], faces[-1]) if shots else None
            if got is not None:
                end[k] = (got[0], got[1], False)
        for a, b in itertools.combinations(end, 2):
            if not fine(end[a], end[b]):
                return float("inf"), a, b, end[a], end[b]
        return None

    def _snap(self, movers):
        return ({k: (len(m.shots), list(m.cat), m.face, list(m.overlays), m._moving) for k, m in movers.items()},
                len(self.fx), self.forced, self.crowded)

    def _undo(self, movers, snap):
        each, nfx, self.forced, self.crowded = snap
        for k, m in movers.items():
            n, cat, face, overlays, moving = each[k]
            del m.shots[n:]
            del m.faces[n:]
            m.cat, m.face, m.overlays, m._moving = cat, face, overlays, moving
        del self.fx[nfx:]

    def _pause(self) -> None:
        """(Planning) the frame's slice used up: on in the next frame (Job)."""
        if self.job is not None:
            self.job.pause()

    def _try(self, movers, *variants) -> bool:
        """The first of ``variants`` (each plans something, or returns False when it can't) that keeps every two pets
        ``fine``; none of them: nothing is planned."""
        self._sync(movers)
        e0 = max((m.elapsed for m in movers.values()), default=0)
        for n, variant in enumerate(variants):
            if n and self._work > WORK:                    # (a round that has tried enough: the first way or none)
                break
            self._pause()
            self._work += 1
            snap = self._snap(movers)
            self._depth += 1
            try:
                planned = variant() is not False
            finally:
                self._depth -= 1
            if planned:
                self._sync(movers)
                self._pause()
                if self._clash(movers, e0) is None:
                    return True
            self._undo(movers, snap)
        return False

    # -- where they go ------------------------------------------------------------------------------------------
    def cover(self, art, x, y, tags, face=1) -> tuple:
        """The box every frame of each of ``tags`` covers with the feet at (x, y) (worked out once per row)."""
        key = ("cover", id(art), tags, y, face)
        rel = self._bb.get(key)
        if rel is None:
            b = None
            for tag in tags:
                o = box(art, self.stage, 0, y, tag, face=face)
                b = o if b is None else (min(b[0], o[0]), min(b[1], o[1]), max(b[2], o[2]), max(b[3], o[3]))
            rel = self._bb[key] = b
        fx = math.floor(x + 0.5)
        return (rel[0] + fx, rel[1], rel[2] + fx, rel[3])

    def place(self, wants, fixed=(), bounds=None, tags=None) -> list:
        """x, y for each of ``wants`` [(art, x, row, tag, face)] in turn, nearest its x and row first, on clear floor
        and inside ``bounds`` (the stage patch unless given), at least GAP px from each other and from ``fixed`` boxes
        (in every frame of ``tag``, and of each of ``tags`` if given)."""
        boxes, out = list(fixed), []
        x0 = self.floor.x0
        lo, hi = bounds or (x0 + 1, min(self.stage.w, x0 + self.vw) - 1)
        lo, hi = math.ceil(lo), math.floor(hi)             # (whole pixels, inside what was asked)
        for art, px, row, tag, face in wants:
            rows = [row] + [r for k in range(1, 40) for r in (row - k, row + k) if self.floor.top <= r <= self.floor.front]
            best = None

            def cover(x, r, art=art, tag=tag, face=face):
                return self.cover(art, x, r, (tag, *(tags or ())), face)
            c = round(px)
            reach = (c - (hi - lo) - 1, c + (hi - lo) + 1)   # (as far either way as the patch is wide)
            for r in rows:
                best = self._nearest(c, r, cover(0, r), boxes, max(lo, reach[0]), min(hi, reach[1]), lo, hi)
                if best is not None:
                    break
            if best is None:                               # (no room for all of them: the nearest spot, and said)
                self.crowded = True
                x = max(lo, min(hi, round(px)))
                best = (x, row, cover(x, row))
            out.append(best[:2])
            boxes.append(best[2])
        return out

    def _nearest(self, c, r, rel, boxes, x_lo, x_hi, lo, hi):
        """The column nearest ``c`` (the left one of two as near) on row ``r`` where a pet whose box is ``rel`` with
        its feet at column 0 stands on clear floor, its box inside lo..hi and GAP from every one of ``boxes``:
        (x, r, box), or None. Worked out a stretch at a time, not a column at a time (planning stays quick)."""
        x_lo, x_hi = max(x_lo, lo - rel[0]), min(x_hi, hi + 1 - rel[2])
        if x_lo > x_hi:
            return None
        cut = []                                           # columns where it would be too near one of ``boxes``
        for o in boxes:
            if o[1] - rel[3] >= GAP or rel[1] - o[3] >= GAP:
                continue                                   # (rows apart: anywhere along it is fine)
            cut.append((o[0] - GAP - rel[2] + 1, o[2] + GAP - rel[0] - 1))
        best = None
        for a, b in self.floor.clear(r, x_lo, x_hi):
            spans = [(a, b)]
            for ca, cb in cut:
                spans = [p for sa, sb in spans for p in ((sa, min(sb, ca - 1)), (max(sa, cb + 1), sb)) if p[0] <= p[1]]
            for sa, sb in spans:
                x = min(max(c, sa), sb)
                if best is None or (abs(x - c), x - c) < (abs(best - c), best - c):
                    best = x
        if best is None:
            return None
        return best, r, (rel[0] + best, rel[1], rel[2] + best, rel[3])

    def slots(self, order, movers=None) -> dict:
        """Where each pet settles (host first, at the front): the mock-up's spots (host left of middle, the middle
        pet right, the back one between; or the mirror of that when the host is right of the others now), kept GAP
        apart. The visitors take the two spots in the order they stand now, so nobody has to pass anybody. When they
        don't all fit, the host shifts and the two visitors' spots swap rows until they do."""
        guests = order[1:3]
        now = {k: (movers[k].cat[0] if movers and k in movers else self.stage.w) for k in order}
        mirror = sum(now[k] < now[order[0]] for k in guests) > len(guests) / 2
        by_x = tuple(sorted(guests, key=lambda k: (now[k], k)))
        memo = ("slots", tuple(order), mirror, by_x)
        if memo not in self._bb:
            self._bb[memo] = (self._slots(order, guests, mirror, by_x), self.crowded)
        spots, self.crowded = self._bb[memo]
        return dict(spots)

    def _slots(self, order, guests, mirror, by_x) -> dict:
        host = self.actors[order[0]]
        prefs = [0.69, 0.27, 0.48] if mirror else [0.31, 0.73, 0.52]
        first = None
        door = self.door                                   # (the way to the door kept clear, if there's room)
        lane = (door["x"] - 12, door["top"], self.stage.w + 40, door["row"] + 2)
        for clear, walks, shift, swap in [(ln, wk, sh, sw) for ln, wk in ((True, True), (True, False), (False, True), (False, False))
                                          for sh in (0, -3, 3, -6, 6, -9, 9, -12, 12, -16, 16) for sw in (False, True)]:
                tags = ("walk_left", "walk_right") if walks else None   # (room to walk up and sit, if there is)
                xs = [prefs[1], prefs[2]] if not swap else [prefs[2], prefs[1]]
                self.crowded = False
                self._pause()
                hx, hy = self.place([(host.art, self.floor.x0 + self.vw * prefs[0] + shift, self.rows[0], "meow_sit", 1)],
                                    [lane] if clear else (), tags=tags)[0]
                fixed = [box(host.art, self.stage, hx, hy, "meow_sit")]
                for tag in tags or ():
                    o = box(host.art, self.stage, hx, hy, tag)
                    fixed[0] = (min(fixed[0][0], o[0]), min(fixed[0][1], o[1]), max(fixed[0][2], o[2]), max(fixed[0][3], o[3]))
                # the spots, then who takes which: the one further right now takes the spot further right
                cells = sorted(range(len(guests)), key=lambda n: xs[n])
                who = {by_x[i]: cells[i] for i in range(len(guests))}
                wants = []
                for k in guests:
                    n = who[k]
                    x = self.floor.x0 + self.vw * xs[n]
                    wants.append((self.actors[k].art, x, self.rows[1 + n], "meow_sit", -1 if x > hx else 1))
                got = self.place(wants, fixed + ([lane] if clear else []), tags=tags)
                spots = {order[0]: (hx, hy), **{k: got[n] for n, k in enumerate(guests)}}
                turned = [fixed[0]] + [self.cover(self.actors[k].art, *got[n], ("meow_sit", *(tags or ())),
                                                  1 if got[n][0] < hx else -1) for n, k in enumerate(guests)]
                if not all(apart(a, b) for a, b in itertools.combinations(turned, 2)):
                    self.crowded = True                    # (turned to the host where they ended up, they'd touch)
                first = first or spots
                if not self.crowded:
                    return spots
        self.crowded = True
        return first

    # -- planning ----------------------------------------------------------------------------------------------
    def mover(self, a: Actor, t: float, start=None) -> Mover:
        if start is not None or not a.shots:
            x, y = start or (self.outside(a.art), self.door["row"])
            return Mover(a.art, self.stage, room="day", cat=[x, y], ball=None, free=True, face=-1)
        shot, face = a.at(t)
        m = Mover(a.art, self.stage, room="day", cat=list(shot.cat), ball=None, free=True, face=face, enter=shot)
        if shot.tag in LYING:
            m.overlays = [o for o in shot.overlays if o[0] == "zzz"]
        return m

    def replan(self, t: float, roster: list, waving: set, leaving: set) -> None:
        """From ``t`` on: ``roster`` [(key, art)] (the host first) play; ``leaving`` walk out by the door; the rest
        of the plan after ``t`` is dropped."""
        keep = {k for k, _ in roster} | leaving
        for k in list(self.actors):
            if k not in keep:
                del self.actors[k]
            elif k not in leaving:
                self.actors[k].leaving = False             # (one that went and is back again plays on)
        self.since = min(self.since, t) if self.job is not None else t   # (asked for at ``request``'s clock)
        self.retry_at = None
        t = self._calm(t)                                  # (never part-way past another: that one finishes first)
        leavers = [k for k in leaving if k in self.actors and (not self.actors[k].leaving or self.actors[k].end > t)]
        self.asked_out = {k: w for k, w in self.asked_out.items() if k in leavers}
        if not leavers:
            self._no_way = set()
        staying = []                                       # (going home as soon as the way to the door is clear)
        if leavers:
            # out by the door, clear of the rest: now if that can be done, else at the first moment of what was planned
            # that it can (a few seconds on, or once this play is over: the pet finishes what it was doing; the end of
            # a round has everyone in their places, clear of the way to the door), else now anyway
            here = [k for k, _ in roster if k in self.actors]
            stops = sorted({t, *(t + w for w in range(500, 6001, 500)),
                            *(e for _, _, e in self.marks if t < e < t + EXIT_AHEAD),
                            *([self.until] if t < self.until < t + EXIT_AHEAD else [])})
            for at in stops:
                if at != t and self._calm(at) != at:       # (someone part-way past another then: not from there)
                    continue
                movers = {k: self.mover(self.actors[k], at) for k in here + leavers}
                seen = (tuple(sorted(leavers)), tuple((k, m.last.tag, m.last.index, tuple(m.cat), m.face, tuple(m.overlays))
                                                      for k, m in sorted(movers.items())))
                if seen in self._no_way:                   # (just where they were when no way out was found: none now)
                    continue
                self._work = 0
                if self._exit(movers, leavers, force=False):
                    break
                self._no_way.add(seen)
            else:
                first = min(self.asked_out.setdefault(k, t) for k in leavers)
                if t - first < LEAVE_MOST and len(here) + len(leavers) <= 3 and not any(self.actors[k].leaving for k in leavers):
                    staying, leavers = leavers, []         # (it plays on a moment and tries again: a second after
                    self.retry_at = (self.since if self.job is not None else t) + 1000   # this was asked for)
                else:
                    at = t
                    movers = {k: self.mover(self.actors[k], at) for k in here + leavers}
                    self._exit(movers, leavers, force=True)
        if leavers:
            for k in leavers:
                self.actors[k].leaving = True
                self._commit(self.actors[k], movers.pop(k), at)
            for k in here:                                 # (what they did till then stays; the wait out by the door)
                self._commit(self.actors[k], movers[k], at)
            t = at + max((m.elapsed for m in movers.values()), default=0)
        roster = list(roster) + [(k, self.actors[k].art) for k in staying]
        movers = {}
        for k, art in roster:
            if k not in self.actors:                      # a newcomer: in at the door
                self.actors[k] = Actor(k, art)
                m = movers[k] = self.mover(self.actors[k], t, start=(self.outside(art), self.door["row"]))
                m.hold("walk_left", STANCE[0], 500)       # (the door opens: out of sight a moment)
            else:
                movers[k] = self.mover(self.actors[k], t)
        self.fx = [e for e in self.fx if e[1] < t]
        for k, a in self.actors.items():
            if not a.leaving:
                a.shots = [s for s in a.shots if s[0] < t]
        order = [k for k, _ in roster]
        self.waving = set(waving)
        self.until = self._plan(t, order, movers, first=True)

    def _quiet(self, t: float) -> bool:
        """At clock ``t`` (of what's planned), is every two pets in the room GAP apart (nobody part-way past anybody)?"""
        now = self.states(t)
        return all(apart(now[a][0], now[b][0]) for a, b in itertools.combinations(now, 2))

    def _calm(self, t: float) -> float:
        """The first moment from ``t`` on, in what's planned, when every two pets have been GAP apart for BREAK_MS
        (nobody part-way past anybody): a plan made afresh starts there, so a pass is never cut short with one pet
        left standing over another, nor carried on into the new plan (whose checks would count it from naught and
        let it run past PASS_MS). The end of a round is always such a moment (everyone sits GAP apart there)."""
        start = t - BREAK_MS
        times = [start] + sorted({at for a in self.actors.values() for at, _, _ in a.shots if start < at <= self.until})
        since = None                                       # (since when they've all been apart)
        for n, at in enumerate(times):
            if n % 64 == 63:
                self._pause()
            if not self._quiet(at):
                since = None
                continue
            since = at if since is None else since
            cut = max(t, since + BREAK_MS)
            if n + 1 == len(times) or times[n + 1] > cut:   # (still all apart then)
                return cut
        return max(t, self.until)

    def _commit(self, a: Actor, m: Mover, t: float) -> None:
        a.shots = [s for s in a.shots if s[0] < t]
        at = t
        for shot, face in zip(m.shots, m.faces):
            a.shots.append((at, shot, face))
            at += shot.ms

    def _up(self, m: Mover) -> None:
        m.overlays = [o for o in m.overlays if o[0] != "zzz"]
        m.get_up()

    def _sync(self, movers: dict) -> None:
        end = max((m.elapsed for m in movers.values()), default=0)
        for m in movers.values():
            pad = end - m.elapsed
            if pad > 0:
                last = m.last
                tag, i = (last.tag, last.index) if last is not None else ("meow_sit", 0)
                if tag.startswith("walk") and i not in STANCE:
                    i = STANCE[0]
                m.hold(tag, i, pad)

    def _move(self, movers: dict, targets: dict) -> None:
        """Each pet in ``targets`` walks to its spot without running into anybody: all at once if that's fine, else
        one at a time (whoever's way is clear first), round by another floor row if need be; a pet with no way
        there that keeps clear of the others stays where it is (and tries again next time)."""
        want = {k: xy for k, xy in targets.items() if math.hypot(movers[k].cat[0] - xy[0], movers[k].cat[1] - xy[1]) > 0.5}
        if not want:
            return

        def go(keys, via=None):
            def run():
                for k in keys:
                    self._up(movers[k])
                self._sync(movers)
                for k in keys:
                    m = movers[k]
                    if via is not None:
                        m.go(m.cat[0], via)
                        m.go(want[k][0], via)
                    m.go(*want[k])
            return run
        keys = sorted(want, key=lambda k: -abs(movers[k].cat[0] - want[k][0]))   # (the furthest to go first)

        def one_by_one(seq, via=None):
            def run():
                for k in seq:
                    go([k], via)()
                    self._sync(movers)
            return run
        rows = sorted({self.rows[1], self.floor.front}, reverse=True)   # (round by the front or middle, never the back)
        orders = list(itertools.permutations(keys))
        if self._try(movers, go(keys), *[one_by_one(seq) for seq in orders],
                     *[one_by_one(seq, r) for r in rows for seq in orders[:2]]):
            return
        left = dict(want)
        while left:
            near = sorted(left, key=lambda k: abs(movers[k].cat[0] - left[k][0]))
            done = next((k for k in near if self._try(movers, go([k]), *[go([k], r) for r in rows])), None)
            if done is None:                               # (no way keeps them apart: it stays where it is for now)
                done = near[0]
                if not self._depth:
                    self.log.append(("stayed", done, tuple(movers[done].cat), left[done]))
            del left[done]

    def _exit(self, movers, keys, force=True) -> bool:
        """``keys`` go home: to the door and out of it, clear of everybody (the rest wait a moment, or step aside);
        with no clear way at all, they go anyway (and it's said: ``forced``)."""
        door = (self.door["x"], self.door["row"])

        def trot():                                        # (a quick trot past the others, straight out)
            for k in keys:
                self._up(movers[k])
            self._sync(movers)
            for k in keys:
                m = movers[k]
                m.walk_to(*door, speed=1.8)
                m.walk_to(self.outside(self.actors[k].art), door[1], speed=1.8)
                m.hold("walk_right", STANCE[0], 400)

        def go(aside):
            def run():
                back = {}
                stay = [k for k in movers if k not in keys]
                held = [self.cover(self.actors[k].art, movers[k].cat[0], movers[k].cat[1], ("meow_sit", "walk_left", "walk_right"))
                        for k in keys]                     # (where the ones going stand now)
                if aside == "back":                        # the others step back up the floor, out of the way
                    far = self.floor.top if abs(self.floor.top - door[1]) >= abs(self.floor.front - door[1]) else self.floor.front
                    self.crowded = False
                    got = self.place([(self.actors[k].art, movers[k].cat[0], far, "meow_sit", 1) for k in stay], held,
                                     bounds=(1, self.stage.w - 1))
                    if self.crowded:
                        return False
                    self._move(movers, dict(zip(stay, got)))
                elif aside:                                # the ones in the way to the door move out of it first
                    lane = (min(movers[k].cat[0] for k in keys) - 4, self.door["top"], self.stage.w + 40, door[1] + 3)
                    boxes = {k: self.cover(self.actors[k].art, *movers[k].cat, ("meow_sit", "walk_left", "walk_right"))
                             for k in stay}
                    move = [k for k in stay if not apart(boxes[k], lane)]
                    if not move:
                        return False
                    if aside == "door":                    # (the ones by the door pop out first, and back after)
                        was = self._out(movers, move)
                        if any(self.seen(k, movers[k]) is not None for k in move):
                            return False                   # (one couldn't get out: this way is no good)
                        back.update(was)
                if aside is True:
                    self.crowded = False
                    got = self.place([(self.actors[k].art, lane[0] - 12, movers[k].cat[1], "meow_sit", 1) for k in move],
                                     held + [lane] + [b for k, b in boxes.items() if k not in move],
                                     bounds=(1, self.stage.w - 1), tags=("walk_left", "walk_right"))
                    if self.crowded:
                        return False
                    self._move(movers, dict(zip(move, got)))
                gone = {k: (self.outside(self.actors[k].art), door[1]) for k in keys}
                self._move(movers, gone)                   # (to the door and straight on through it)
                if any(math.hypot(movers[k].cat[0] - gone[k][0], movers[k].cat[1] - gone[k][1]) > 0.5 for k in keys):
                    return False                           # (one couldn't get out)
                for k in keys:
                    movers[k].hold("walk_right", STANCE[0], 400)
                if back:
                    self._sync(movers)
                    self._move(movers, back)
            return run
        if self._try(movers, go(False), go("back"), go(True), go("door"), trot):
            return True
        if force:
            for k in keys:
                m = movers[k]
                self._up(m)
                m.go(*door)
                m.walk_to(self.outside(self.actors[k].art), door[1])
                m.hold("walk_right", STANCE[0], 400)
            self._sync(movers)
            self.forced += 1
            self.log.append(("out anyway", keys))
        return force

    def _out(self, movers, keys) -> dict:
        """``keys`` step out of the door to wait their turn (a small room with three pets in it): where they were."""
        was = {k: tuple(movers[k].cat) for k in keys}
        self._move(movers, {k: (self.outside(self.actors[k].art), self.door["row"]) for k in keys})
        return was

    def _plan(self, t: float, order: list, movers: dict, first=False) -> float:
        """One round of play from ``t``: settle, then the next activity (hello, chase, nap in turn), then a wave if
        it's time. Returns when it ends."""
        self._work = 0
        self._settle(order, movers)
        if len(order) > 1:
            if self.waving & set(order):
                self._try(movers, lambda: self._goodbye(order, movers, t))
            activity = ("hello", "chase", "nap")[self.cycle % 3]
            self.cycle += 1
            began = movers[order[0]].elapsed
            getattr(self, "_" + activity)(order, movers, t)
            self.marks.append((activity, t + began, t + movers[order[0]].elapsed))   # (proofs and tests)
            self._settle(order, movers)
        else:
            for m in movers.values():
                m.hold("meow_sit", 0, 3000)
        self._sync(movers)
        for k, m in movers.items():
            self._commit(self.actors[k], m, t)
        return t + max(m.elapsed for m in movers.values())

    def _face_host(self, order, movers):
        hx = movers[order[0]].cat[0]
        for k in order[1:]:
            movers[k].face = 1 if movers[k].cat[0] < hx else -1
        if len(order) > 1:
            movers[order[0]].face = 1 if movers[order[1]].cat[0] > hx else -1

    def _settle(self, order, movers):
        """Everyone up, to their spots (slots), turned to the host, sitting a moment."""
        if not self._try(movers, lambda: [self._up(m) for m in movers.values()]):
            for m in movers.values():                      # (one at a time, any that can)
                self._try(movers, lambda m=m: self._up(m))
        self._move(movers, self.slots(order, movers))

        def sit(turn):
            if turn:
                self._face_host(order, movers)
            for m in movers.values():
                m.hold("meow_sit", 0, 900)
        if not self._try(movers, lambda: sit(True), lambda: sit(False)):
            self._sync(movers)                             # (as they are: they stand clear already)
            for m in movers.values():
                last = m.last
                m.hold(last.tag if last else "meow_sit", (last.index if last else 0) if not (last and last.tag.startswith("walk")) else STANCE[0], 900)
        self._sync(movers)

    def _hello(self, order, movers, t0):
        """Each visitor in turn: up to the host nose to nose, a heart, back to its spot. If the other visitor is in
        the way it steps aside first, or (a small room) waits outside the door a moment; or the host goes to a corner
        of the floor to say hello there (with no way at all, that visitor's hello is left out this round)."""
        for k in order[1:]:
            host = movers[order[0]]
            sides = sorted((1, -1), key=lambda s: sum(1 for o in order[1:] if o != k and
                                                      (movers[o].cat[0] - host.cat[0]) * s > 0))   # the clear side first
            corners = []
            for r in sorted({self.rows[0], self.rows[1], self.rows[2], self.floor.top}, reverse=True):
                lo, hi = self.run(r)
                if hi > lo:
                    corners += [(lo + 8, r, 1), (hi - 8, r, -1)]
            self._try(movers, *[lambda s=s, aside=aside, k=k: self._greet(order, movers, k, t0, s, aside)
                                for aside in (False, True, "door") for s in sides],
                      *[lambda c=c, k=k: self._greet(order, movers, k, t0, c[2], True, c) for c in corners])
            self._settle(order, movers)

    def _greet(self, order, movers, k, t0, s, aside, corner=None) -> bool:
        host, m = movers[order[0]], movers[k]
        hart, art = self.actors[order[0]].art, self.actors[k].art
        htag, gtag = ("walk_right", "walk_left") if s == 1 else ("walk_left", "walk_right")
        hx, hy = host.cat if corner is None else corner[:2]
        if corner is not None:                             # the host's corner: as far over as its pose lets it
            lo, hi = self.run(hy)
            for x in (range(lo, hi + 1) if s == 1 else range(hi, lo - 1, -1)):
                b = box(hart, self.stage, x, hy, htag, STANCE[0])
                if b[0] >= 1 and b[2] <= self.stage.w - 1 and not self.floor.blocked(x, hy):
                    hx = x
                    break
        hb = box(hart, self.stage, hx, hy, htag, STANCE[0])
        spot = None
        for d in range(4, 60):                             # beside the host on its row, noses GAP apart
            x = hx + s * d
            if self.floor.blocked(x, hy) or not 1 <= x <= self.stage.w - 1:
                continue
            gb = box(art, self.stage, x, hy, gtag, STANCE[0])
            if apart(hb, gb) and (gb[0] - hb[2] if s == 1 else hb[0] - gb[2]) <= GAP + 1:
                spot = (x, gb)
                break
        if spot is None:
            return False
        x, gb = spot
        others = [o for o in order[1:] if o != k]
        was = {o: tuple(movers[o].cat) for o in order}
        if aside == "door":                                # (the other visitor waits outside a moment)
            if not others:
                return False
            self._out(movers, others)
        elif aside:
            if not others:
                return False
            lo, hi = 1, self.stage.w - 1
            far = hi if s == 1 else lo                     # the far side of the greeting
            self.crowded = False
            got = self.place([(self.actors[o].art, far, self.rows[2], "meow_sit", -s) for o in others],
                             fixed=[hb, gb], bounds=(lo, hi), tags=("walk_left", "walk_right"))
            if self.crowded:
                return False
            self._move(movers, {o: got[n] for n, o in enumerate(others)})
        if corner is not None:
            self._move(movers, {order[0]: (hx, hy)})
        self._move(movers, {k: (x, hy)})
        self._sync(movers)
        host.face, m.face = s, -s
        for mm in (host, m):                               # side on, facing each other
            mm.hold("walk_right" if mm.face == 1 else "walk_left", STANCE[0], 400)
        self._sync(movers)
        mid = (hx + x) / 2                                 # the heart: between their noses, over their heads
        above = min(hb[1], gb[1]) - 1
        self.fx.append(("heart", t0 + host.elapsed, t0 + host.elapsed + HEART_MS, (mid, above)))
        for mm in (host, m):
            mm.hold("walk_right" if mm.face == 1 else "walk_left", STANCE[0], HEART_MS)
        self._sync(movers)
        for mm in (host, m):
            mm.hold("meow_sit", 0, 500)
        self._move(movers, {k: was[k]})                    # back the way they came: the visitor, the host, the rest
        if corner is not None:
            self._move(movers, {order[0]: was[order[0]]})
        if aside:
            self._move(movers, {o: was[o] for o in others})
        return True

    def _chase(self, order, movers, t0):
        """Two pets chase (three in a large room, each on its own row), in a line across the room's whole floor and
        back, twice: all one way, then all turn at once and the last leads back, so the chaser becomes the chased and
        nobody runs through anybody. A third pet in a small or medium room sits and watches from the back row."""
        large = self.stage.w >= 128
        counts = [n for n in ((3, 2) if large else (2,)) if n <= len(order)]
        watchers = sorted(order[1:], key=lambda k: (movers[k].cat[1], k))   # (the one furthest back first)

        def outside(w, extra=2):                           # (no room to watch: it waits outside the door)
            def run():
                self._strict = set()
                was = self._out(movers, [w])
                if self.seen(w, movers[w]) is not None:
                    return False                           # (it couldn't get out)
                if self._run([k for k in order if k != w], movers, 2, extra) is False:
                    return False
                self._move(movers, was)
            return run
        def watching(n, extra, w):                         # (nobody runs past the one watching, even a row away)
            def run():
                self._strict = {w} if w else set()
                return self._run(order, movers, n, extra, w)
            return run
        try:
            ways = [watching(n, 2, w) for n in counts for w in (watchers if n < len(order) else [None])]
            ways += [outside(w, extra) for extra in (2, 5, 9) for w in watchers] if len(order) > 2 else []
            ways += [watching(n, extra, w) for n in counts for extra in (5, 9) for w in (watchers if n < len(order) else [None])]
            self._try(movers, *ways)
        finally:
            self._strict = set()

    def _run(self, order, movers, n, extra, watcher=None) -> bool:
        if watcher is not None:                             # it sits and watches where it is
            runners = [k for k in order if k != watcher]
            wy = movers[watcher].cat[1]
            ok = [r for r in range(self.floor.top, self.floor.front + 1) if abs(r - wy) >= ROW_SEP]
        else:
            runners = list(order)
            ok = list(range(self.floor.top, self.floor.front + 1))
        if len(ok) < 1:
            return False
        # a row each (the host's furthest forward, each a row or more apart), with the most floor they all share
        best = None
        for rows in itertools.combinations_with_replacement(sorted(ok, reverse=True), len(runners)):
            if len(runners) > 2 and len(set(rows)) < len(rows):
                continue                                    # (three chasing: each on its own row)
            lo = max(self.run(r)[0] for r in rows)
            hi = min(self.run(r)[1] for r in rows)
            if any(self.run(r)[1] <= self.run(r)[0] for r in rows):
                continue
            score = (hi - lo, len(set(rows)), -abs(rows[0] - self.rows[0]))
            if best is None or score > best[0]:
                best = (score, rows, lo, hi)
        if best is None:
            return False
        _, rows, lo, hi = best
        lane = dict(zip(runners, rows))                     # host first: the front-most row
        if watcher is not None:                             # the chase keeps to one side of the one watching
            w = movers[watcher]
            seen = self.seen(watcher, w)
            wb = seen[0] if seen is not None else None
            if wb is not None:
                reach = [self.cover(self.actors[k].art, 0, lane[k], ("walk_left", "walk_right")) for k in runners]
                left, right = max(-b[0] for b in reach), max(b[2] for b in reach)
                sides = [(lo, min(hi, wb[0] - GAP - right)), (max(lo, wb[2] + GAP + left), hi)]
                lo, hi = max(sides, key=lambda x: x[1] - x[0])
        widest = max(box(self.actors[k].art, self.stage, lo, lane[k], tag)[2] - box(self.actors[k].art, self.stage, lo, lane[k], tag)[0]
                     for k in runners for tag in ("walk_right", "walk_left"))
        space = widest + GAP + extra
        line = sorted(runners, key=lambda k: (movers[k].cat[0], k))   # left to right as they stand
        travel = hi - lo - space * (len(line) - 1)
        if travel < 10:
            return False
        ends = {k: (lo + space * j, lo + space * j + travel) for j, k in enumerate(line)}
        self._move(movers, {k: (ends[k][0], lane[k]) for k in line})
        self._sync(movers)
        for leg in range(4):
            self._pause()
            spans = {}
            for k in line:
                m = movers[k]
                if leg == 0:
                    m.overlays = [o for o in m.overlays if o[0] != "dust"] + [("dust",)]
                first = len(m.shots)
                m.walk_to(ends[k][1] if leg % 2 == 0 else ends[k][0], lane[k], speed=SPEED / self.stage.scale(lane[k]))
                spans[k] = (first, sum(s.ms for s in m.shots[first:]))
            longest = max(d for _, d in spans.values())     # all at one pace: each stretched to the slowest's time
            for k, (first, d) in spans.items():
                if d and d < longest:
                    m = movers[k]
                    m.shots[first:] = [replace(s, ms=s.ms * longest / d) for s in m.shots[first:]]
            self._sync(movers)
        for m in movers.values():
            m.overlays = [o for o in m.overlays if o[0] != "dust"]
        return True

    def _nap(self, order, movers, t0):
        """The host in its bed, the visitors lying down near it (or, with no room by the bed, where they are)."""
        def outside(w, bed):                               # (no room for three: one waits outside the door)
            def run():
                was = self._out(movers, [w])
                if self._sleep([k for k in order if k != w], movers, t0, bed) is False:
                    return False
                self._move(movers, was)
            return run
        self._try(movers, lambda: self._sleep(order, movers, t0, True), lambda: self._sleep(order, movers, t0, False),
                  *([outside(w, bed) for bed in (True, False) for w in reversed(order[1:])] if len(order) > 2 else []))

    def _sleep(self, order, movers, t0, bed) -> bool:
        movers = {k: movers[k] for k in order} | {k: m for k, m in movers.items() if k not in order}
        host = movers[order[0]]
        hart = self.actors[order[0]].art
        bx, by = host.bed if bed else tuple(host.cat)
        if self.floor.blocked(bx, by) and not bed:
            return False
        lying = ("sleep2_l", "yawn_sit", "yawn_lie", "meow_sit")
        hbox = box(hart, self.stage, bx, by, "sleep3_l", face=-1)
        for t in lying:
            o = box(hart, self.stage, bx, by, t, face=-1)
            hbox = (min(hbox[0], o[0]), min(hbox[1], o[1]), max(hbox[2], o[2]), max(hbox[3], o[3]))
        side = 1 if bx < self.stage.w / 2 else -1
        wants = [(self.actors[k].art, bx + (18 + 14 * n) * side, self.rows[1 + n] + (1 if n == 0 else 0), "sleep3_l", -1)
                 for n, k in enumerate(order[1:3])]
        self.crowded = False
        near = math.floor(bx + 0.5)                       # (the bed's column: bounds are whole pixels)
        got = self.place(wants, [hbox], bounds=(max(1, near - 60), min(self.stage.w - 1, near + 60)), tags=lying)
        if self.crowded:
            return False
        self._move(movers, {order[0]: (bx, by), **{k: got[n] for n, k in enumerate(order[1:3])}})
        self._sync(movers)
        for k in order:
            m = movers[k]
            m.face = -1
            m.play("yawn_sit")
            m.play("sleep2_l")
        self._sync(movers)
        for k in order:
            m = movers[k]
            m.overlays = [o for o in m.overlays if o[0] != "zzz"] + [("zzz", ZZZ)]
            began = m.elapsed
            m.play("sleep3_l", loops=8)
            self.fx.append(("zzz", t0 + began, t0 + m.elapsed, k))
        self._sync(movers)
        for k in order:
            self._up(movers[k])
        return True

    def _goodbye(self, order, movers, t0):
        """Its last minute: the visitor waves to the host."""
        self._face_host(order, movers)
        for k in order[1:]:
            if k not in self.waving:
                continue
            m = movers[k]
            m.play("on_hind_legs", frames=[0, 1, 2])
            self.fx.append(("wave", t0 + m.elapsed, t0 + m.elapsed + 1600, k))
            m.hold("on_hind_legs", 2, 1600)
            m.play("on_hind_legs", frames=[1, 0])
        self._sync(movers)

    def extend(self, t: float, order: list) -> None:
        """Plan the next round once the clock nears the end of this one (and forget what's long gone)."""
        movers = {k: self.mover(self.actors[k], self.until) for k in order}
        self.until = self._plan(self.until, order, movers)
        for a in self.actors.values():
            while len(a.shots) > 2 and a.shots[1][0] < t - 5000:
                a.shots.pop(0)
        self.fx = [e for e in self.fx if e[2] > t - 5000]

    # -- planning a slice a frame (Job) ---------------------------------------------------------------------------
    def _save(self) -> dict:
        """What a plan may change, to put back if it's given up."""
        return {"actors": dict(self.actors), "each": {k: (a.leaving, list(a.shots)) for k, a in self.actors.items()},
                "fx": list(self.fx), "marks": list(self.marks), "log": len(self.log),
                "plain": {k: getattr(self, k) for k in ("cycle", "forced", "crowded", "until", "since", "retry_at")},
                "asked_out": dict(self.asked_out), "waving": set(getattr(self, "waving", ()))}

    def _restore(self, snap: dict) -> None:
        self.actors = dict(snap["actors"])
        for k, (leaving, shots) in snap["each"].items():
            self.actors[k].leaving, self.actors[k].shots = leaving, shots
        self.fx, self.marks = snap["fx"], snap["marks"]
        del self.log[snap["log"]:]
        for k, v in snap["plain"].items():
            setattr(self, k, v)
        self.asked_out, self.waving = snap["asked_out"], snap["waving"]
        self._strict, self._depth = set(), 0

    def _start(self, kind: str, at: float, work) -> None:
        job = Job(None, at, kind, self._save())

        def run():
            try:
                work()
            finally:
                self.job = None if self.job is job else self.job
        job._work = run
        self.job = job

    def drop_job(self) -> None:
        """Give up the plan being worked out (what it changed is put back)."""
        job, self.job = self.job, None
        if job is not None:
            job.cancel()
            self._restore(job.snap)

    def _work_on(self, clock: float) -> None:
        """A slice of the plan being worked out; all the rest of it once its start is due (``hurried``)."""
        job = self.job
        if job is None:
            return
        try:
            if not job.step() and clock >= job.at - 100:  # (due: the rest of it now)
                self.hurried += 1
                job.finish()
        except BaseException:
            self.job = None
            raise
        if job.done:
            self.job = None if self.job is job else self.job
            if job.cancelled:                              # (given up by itself: nobody came back for it)
                self._restore(job.snap)

    def request(self, clock: float, roster: list, waving: set, leaving: set) -> None:
        """Who's here changed: the play from ``LEAD_MS`` on is planned afresh (``replan``), a slice a frame; until
        then the plan there is plays on."""
        self.drop_job()
        at = clock + LEAD_MS
        self.since = clock                                 # (seen now: not asked again for a clock set back)
        self._start("replan", at, lambda: self.replan(at, roster, waving, leaving))

    def keep_up(self, clock: float, order: list) -> None:
        """Each frame: a slice of the plan being worked out, and the next round begun ``AHEAD_MS`` before this one
        ends. A plan that is due is finished there and then; a clock far past the plan catches up at once."""
        self._work_on(clock)
        if self.job is None and clock > self.until - AHEAD_MS:
            if clock > self.until - 1000:                  # (behind: no time to spread it)
                while clock > self.until - 1000:
                    self.extend(clock, order)
                return
            at = self.until
            self._start("extend", at, lambda: self.extend(clock, order))
            self._work_on(clock)

    def homecoming(self, t: float, key: str) -> None:
        """Just its own pet: in at the door, a wave, then it sits a moment."""
        a = self.actors[key]
        row = self.door["row"]
        m = self.mover(a, t, start=(self.outside(a.art), row))
        m.hold("walk_left", STANCE[0], 500)
        inside = self.door["x"] - 14
        while self.floor.blocked(inside, row) and inside > self.door["x"] - 40:
            inside -= 2
        m.walk_to(inside, row)
        m.face = -1
        m.hold("walk_left", STANCE[0], 300)
        m.play("on_hind_legs", frames=[0, 1, 2])
        self.fx.append(("wave", t + m.elapsed, t + m.elapsed + 1800, key))
        m.hold("on_hind_legs", 2, 1800)
        m.play("on_hind_legs", frames=[1, 0])
        m.hold("meow_sit", 0, HOME_MS)
        self._commit(a, m, t)
        self.since = t
        self.until = t + 10 ** 9

    # -- drawing ----------------------------------------------------------------------------------------------
    def at_door(self, a: Actor, t: float) -> bool:
        if not a.shots or t < a.shots[0][0]:
            return False
        shot, _ = a.at(t)
        return shot.cat[0] > self.door["o_left"] - 1

    def frame(self, room: Image.Image, t: float, ball=None) -> tuple[Image.Image, list]:
        """The whole room at clock ``t`` with every pet in it, back to front (the room's pieces too, so a pet goes
        behind what stands in front of it), and the overlays. Returns (image, [(key, Shot, face, box)]). While a pet
        is at the door, the door shows, and the pet is out of sight past its opening."""
        img = room.convert("RGBA")
        door = self.door
        opening = any(self.at_door(a, t) or self.at_door(a, t - 700) or self.at_door(a, t + 700)
                      for a in self.actors.values() if not (a.leaving and t > a.end + 700))
        if opening:
            _paste(img, door["pic"], door["left"], door["top"])
        bare = img.copy()
        things, seen = [], []
        for key, px, py, mask, _name in self.room_pieces:
            things.append((key, 0, lambda im, px=px, py=py, mask=mask: im.paste(bare.crop((px, py, px + mask.width, py + mask.height)), (px, py), mask)))
        if ball is not None:
            art, pic, (bx, by) = ball
            s = self.stage.scale(by)
            small = at_size(pic, max(1, round(pic.height * s)), art.sized)
            left = round(bx + art.ball_at[0] * s)
            top = round(by + art.ball_at[1] + pic.height - small.height)
            things.append((by - 1, 2, lambda im, small=small, left=left, top=top: _paste(im, small, left, top)))
        for a in self.actors.values():
            if not a.shots or (a.leaving and t > a.end):
                continue
            shot, face = a.at(t)
            frame = a.art.animations[shot.tag][shot.index]
            y = shot.cat[1]
            if self.stage.scale(y) < 1:
                frame = a.art.at_depth(frame, self.stage.rows(a.art.ref_height, y))
            fx, fy = math.floor(shot.cat[0] + 0.5), math.floor(y + 0.5)
            pic, x = frame.image, fx + frame.dx
            if flipped(shot.tag, face):
                pic, x = pic.transpose(Image.Transpose.FLIP_LEFT_RIGHT), fx - (frame.dx + pic.width) + 1
            if fx > door["o_left"] - 1:                    # in the doorway: nothing of it past the opening
                cut = door["o_right"] - x
                if cut <= 0:
                    continue
                if cut < pic.width:
                    pic = pic.crop((0, 0, cut, pic.height))
            bb = pic.getbbox()
            if bb is None:
                continue
            seen.append((a.key, shot, face, (x + bb[0], fy + frame.dy + bb[1], x + bb[2], fy + frame.dy + bb[3])))
            things.append((fy - 1, 1 if not a.host else 1.5, lambda im, pic=pic, x=x, y=fy + frame.dy: _paste(im, pic, x, y)))
        for _, _, draw in sorted(things, key=lambda d: d[:2]):
            draw(img)
        return img, seen

    def overlays(self, img: Image.Image, t: float, seen: list, view: tuple) -> None:
        """Hearts, Zs, the wave marks and dust, over the pets, kept inside ``view`` (x, y, w, h)."""
        from .styles import overlay
        art = pieces()
        draw = ImageDraw.Draw(img)
        where = {k: (shot, face, b) for k, shot, face, b in seen}
        for kind, start, end, data in self.fx:
            if not start <= t < end:
                continue
            age = t - start
            if kind == "heart":
                if end - t < 300 and int(t / 100) % 2:
                    continue                                # it blinks out
                pic = art["heart"]
                x, y = round(data[0] - pic.width / 2), round(data[1] - pic.height - age / HEART_MS * 3)
                _paste(img, pic, max(view[0], x), max(view[1], y))
            elif kind == "wave" and data in where:
                shot, face, b = where[data]
                pic = art["wave0" if int(age / 220) % 2 == 0 else "wave1"]
                x = b[2] if face == 1 else b[0] - pic.width
                _paste(img, pic, max(view[0], min(view[0] + view[2] - pic.width, x)), max(view[1], b[1]))
            elif kind == "zzz" and data in where:
                shot, face, b = where[data]
                head = round(self.actors[data].art.tuning.get("head", 18) * self.stage.scale(shot.cat[1]))
                overlay(draw, ("zzz", ZZZ), age, shot, end - start, view, head)
        for k, (shot, face, b) in where.items():
            if ("dust",) in shot.overlays and shot.moving:
                overlay(draw, ("dust",), t, shot, float("inf"), view)

    def group(self, seen: list, width: int, height: int = 10 ** 6) -> tuple | None:
        """What the Camera keeps in view: every pet if they fit the screen, else the host (council)."""
        if not seen:
            return None
        inside = [s for s in seen if s[3][2] > 0 and s[3][0] < self.stage.w]
        boxes = [s[3] for s in inside] or [seen[0][3]]
        l, tp, r, b = min(x[0] for x in boxes), min(x[1] for x in boxes), max(x[2] for x in boxes), max(s[1].cat[1] for s in inside or seen)
        if r - l + 2 * 3 > width or b - tp + 7 > height:
            host = next((s for s in seen if self.actors[s[0]].host), seen[0])
            l, tp, r, b = host[3][0], host[3][1], host[3][2], host[1].cat[1]
        return (l, tp - 1, r, round(b))


def _paste(img, pic, x, y):
    layer = Image.new("RGBA", img.size)
    layer.paste(pic, (x, y), pic)
    img.alpha_composite(layer)


def sign_spot(room_size, view) -> tuple[int, int]:
    """Where the Sign hangs: high on the wall, towards the door (the right), inside the view."""
    sign = pieces()["sign"]
    w, h = room_size
    return w - sign.width - 5, 1


def away_room(room: Image.Image) -> Image.Image:
    """The visiting pet's home while it's out: as it is, with the Sign on the wall."""
    img = room.convert("RGBA")
    x, y = sign_spot(img.size, None)
    _paste(img, pieces()["sign"], x, y)
    return img


def ball_of(art, stage):
    """Her ball (or the decor's toy) resting at its home, for the host's room: (art, picture, spot)."""
    return art, art.ball, ball_home(art, stage)
