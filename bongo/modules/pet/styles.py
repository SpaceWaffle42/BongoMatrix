"""Pet styles: each mode is a style, Life strings modes together, Wander is an overlay."""
from __future__ import annotations

import bisect
import hashlib
import math

from PIL import Image, ImageDraw

from bongo.module import Style

from .art import H, W, at_size, floor_pieces, lit_night, load, missing, no_art
from bongo.pets import wearing

from . import decor, places, playdate, roam, rooms
from .scenes import BANNER_SLIDE_MS, MODES, STRIDE, TAG_RISE_MS, record_loop, stage_for

# The engine's 3x5 font: tiny, and the same on every panel.
FONT = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111", "3": "111001111001111",
    "4": "101101111001001", "5": "111100111001111", "6": "111100111101111", "7": "111001001001001",
    "8": "111101111101111", "9": "111101111001111", ":": "000010000010000", " ": "000000000000000",
    "A": "010101111101101", "B": "110101110101110", "C": "011100100100011", "D": "110101101101110",
    "E": "111100110100111", "F": "111100110100100", "G": "011100101101011", "H": "101101111101101",
    "I": "111010010010111", "J": "001001001101010", "K": "101101110101101", "L": "100100100100111",
    "M": "101111111101101", "N": "110101101101101", "O": "010101101101010", "P": "110101110100100",
    "Q": "010101101110011", "R": "110101110101101", "S": "011100010001110", "T": "111010010010010",
    "U": "101101101101111", "V": "101101101101010", "W": "101101111111101", "X": "101101010101101",
    "Y": "101101010010010", "Z": "111001010100111", "!": "010010010000010", "?": "110001010000010",
    "'": "010010000000000", "-": "000000111000000", ".": "000000000000010",
}


def text(draw, x, y, s, colour):
    for ch in s.upper():
        for i, bit in enumerate(FONT.get(ch, FONT[" "])):
            if bit == "1":
                draw.point((x + i % 3, y + i // 3), fill=colour)
        x += 4
    return x


CAT_HEAD = 18   # the sitting cat's height the overlays were placed for; a kind's tuning "head" moves them down


def overlay(draw, item, t, shot, life=float("inf"), view=(0, 0, W, H), head=CAT_HEAD):
    """Speech bubbles, Zs, banners and the name tag, drawn over the scene ``t`` ms after the item
    appeared; ``life``: how long it stays, so each comes and goes gently (no Z is ever left mid-air).
    ``view`` is the part of the room on screen (x, y, width, height): they are kept inside it."""
    kind, cx, cy = item[0], int(shot.cat[0]), int(shot.cat[1])
    cy += max(0, CAT_HEAD - head)   # a smaller pet: Zs, bubble, tag and grumble start lower, nearer her head
    vx, vy, vw, vh = view
    if kind == "zzz":
        for k in range(2):
            p = ((t / 120) + k * 12) % 24
            began = t - p * 120                       # when this Z set off from her head
            if p < 20 and began >= 0 and began + 20 * 120 <= life:
                # from her head: the sleeping poses face left, head about 10 px left of her feet point
                y = cy - 14 - int(p) // 2
                if y > vy:                            # a Z that reaches the top of the screen has floated away
                    text(draw, max(vx + 1, cx - 12 - int(p) // 4), y, "Z", item[1])  # never off the left edge
    elif kind == "bubble" and (t // 600) % 2 == 0:
        x, y = min(cx + 6, vx + vw - 5), max(cy - 22, vy + 2)
        draw.rectangle([x - 1, y - 1, x + 3, y + 5], fill=(255, 250, 240))
        draw.point((x, y + 6), fill=(255, 250, 240))
        text(draw, x, y, item[1], (200, 60, 40))
    elif kind == "banner":
        width = len(item[1]) * 4
        top = vy - 7 + banner_rows(t, life)           # slides down in, and back up out
        draw.rectangle([vx, top, vx + vw - 1, top + 6], fill=(26, 19, 0))
        moved = max(0.0, t - BANNER_SLIDE_MS)
        x = vx + vw - int(moved / 1000 * 12)
        if x > vx - width:
            text(draw, x, top + 1, item[1], (255, 181, 71))
    elif kind == "tag":
        name = item[1]
        rise = max(0, min(4, int(t / (TAG_RISE_MS / 4)), int((life - t) / (TAG_RISE_MS / 4))))
        if rise == 0:
            return
        tw = len(name) * 4 - 1
        x = max(vx + 1, min(vx + vw - tw - 2, cx - tw // 2))
        y = max(vy, cy - 27 + (4 - rise))
        draw.rectangle([x - 1, y, x + tw, y + 6], fill=(26, 19, 0))
        text(draw, x, y + 1, name, (255, 227, 179))
    elif kind == "dust" and shot.moving and int(t / 40) % 2 == 0:
        bx = cx - 11 * shot.moving
        fy = int(shot.cat[1])                         # dust stays at her feet
        draw.point((bx, fy - 1), fill=(240, 220, 190))
        draw.point((bx - 2 * shot.moving, fy - 3), fill=(240, 220, 190))
    elif kind == "grumble" and (t // 330) % 2 == 0:
        for k in range(5):
            draw.point((cx - 2 + k, max(vy, cy - 24) + (k + int(t / 110)) % 3), fill=(90, 90, 110))


def lifetimes(timeline, starts, total, loop=True):
    """For each shot, its overlays with when each appeared and when it goes (ms on the loop's clock).
    An overlay that runs on over the loop's end carries on from the start, so it never restarts."""
    n = len(timeline)
    lives = [[] for _ in range(n)]
    for item in {o for shot, _ in timeline for o in shot.overlays}:
        runs, k = [], 0
        while k < n:
            if item in timeline[k][0].overlays:
                j = k
                while j < n and item in timeline[j][0].overlays:
                    j += 1
                runs.append([k, j, starts[k], starts[j] if j < n else total])
                k = j
            else:
                k += 1
        if loop and len(runs) > 1 and runs[0][0] == 0 and runs[-1][1] == n:   # across the wrap: one run
            first, last = runs[0], runs[-1]
            first[2], last[3] = last[2] - total, total + first[3]
            last_end = last[3]
            first[3] = last_end - total
        for k0, k1, began, ended in runs:
            for k in range(k0, k1):
                lives[k].append((item, began, ended))
    return lives


def window(width: int, height: int, feet=None, tall: int = 18, above: int = 1, room=(W, H)) -> tuple[int, int]:
    """The house and the small places are drawn at 64x32 (``room``: a bigger place's size). A smaller
    safe area shows the part of the room the pet is in: where that part starts. ``feet`` is the middle
    of her feet, ``tall`` her height in this pose and ``above`` the rows to keep clear over her head
    (more while a banner is up). Sideways she is in the middle; upright she stands a row above the
    bottom edge (in a room taller than the house: a third of the way up, so the floor in front of her
    shows too), or, when there isn't the height for that, her head comes first. It stops at the walls.
    Without her: the room's middle, floor kept."""
    rw, rh = room
    if feet is None:
        x, y = (rw - width) // 2, rh - height
    else:
        x = round(feet[0] - width / 2)
        y = round(feet[1]) - height + 1 if tall + above + 1 <= height else round(feet[1]) - tall - above
        if rh > H:   # five rows of floor under her; room over her head even up on her hind legs (no hop)
            y = min(y + max(5, height // 6), round(feet[1]) - tall - above)
    return min(max(0, x), max(0, rw - width)), min(max(0, y), max(0, rh - height))


PLAY = {"playing", "toy", "ball", "mouse"}   # scenes and free-roaming actions where she plays with her ball or toy mouse


def on_panel(view: Image.Image, width: int, height: int, beyond: Image.Image | None = None) -> Image.Image:
    """``view`` as a frame of exactly the safe area's size (width x height): a bigger room's view is no larger than the room,
    so on a wider or taller panel than the room it sits at the top left with dark round it, as the small places always have,
    or with ``beyond`` round it: the panel-sized part of a medium room's floor or lawn carried on past its edges
    (_Scene.beyond). (The player lays overlays (the Wander pet, a ribbon) over a frame only when it is the size of the
    panel they are drawn for.)"""
    if view.size == (width, height):
        return view
    out = Image.new("RGB", (width, height)) if beyond is None else beyond.convert("RGB")
    out.paste(view.crop((0, 0, min(width, view.width), min(height, view.height))))
    return out


def fit(scene: Image.Image, width: int, height: int, feet=None, tall: int = 18, above: int = 1) -> Image.Image:
    """The part of the room that ``window`` picks."""
    if (width, height) == scene.size:
        return scene
    x, y = window(width, height, feet, tall, above, scene.size)
    return scene.crop((x, y, x + width, y + height))


class Camera:
    """The view in a room bigger than the screen: steady, not jittery, but still framing her well.
    It frames her as the old camera did, near the middle with room ahead of her as she walks, but moves like the
    steady one: it aims LEAD px ahead of her in the way she is walking and lets her drift ZONE px either side of
    that before it moves; then it moves with her, step for step, so she holds still on screen and the room goes by.
    Changes of aim (she sets off, turns round, stops) glide an even GLIDE px a frame; it never turns straight back
    within TURN_MS; still for STILL_MS, it glides to put her in the middle. It never loses her: up to RUSH a frame
    (more if asked less often, as the dashboard's preview is) to keep her on screen. Up and down it keeps
    FLOOR rows of floor under her and room for her tallest pose. Her ball or toy mouse stays in view while she
    plays if both fit. A gap over FRESH_MS, or the clock going back, starts it afresh with her in the middle.
    While it gets ahead of her she eases back on screen a pixel a step; between her steps it holds still."""
    LEAD = 8              # columns it looks ahead of her while she walks one way
    LEAD_MS = 300         # she has walked one way this long before it looks ahead
    WALK_MS = 400         # she counts as walking for this long after a step (slow walks at the back pause up to ~340 ms)
    TURN_PX = 2           # she has gone this far back the other way before it counts as turning round
    ZONE = 4              # columns she may drift either side of where it aims before it moves
    MARGIN = (3, 0)       # columns / rows kept between her and the edge (sideways: for her ball lean)
    FLOOR = 5             # rows of floor kept under her feet in a room taller than the screen
    GLIDE = 2             # pixels a frame for a glide while she stands (frames are 50 ms at 20 fps)
    CATCH = 1             # while she walks, it gets ahead of her only as she steps: her step and CATCH more
    RUSH = (12, 6)        # the most it moves in one frame to keep all of her on screen
    TURN_MS = 200         # it won't glide back the way it just came within this long
    FRAME_MS = 50         # a frame on the panel (the Pet module draws at 20 fps)
    FRESH_MS = 1000       # after a gap this long (or the clock going back) it starts afresh: her in the middle
    BALL_REACH = 5        # columns either side of her ball or toy mouse kept on screen while she plays
    STILL_MS = 600        # still this long, and the view glides to put her back in the middle

    def __init__(self):
        self.at = None        # (x, y): the view's top left
        self.clock = None     # when it was last asked, in ms
        self.turned = {}      # axis -> (which way, when) it last moved
        self.feet = None      # where her feet were (middle, feet row)
        self.still = None     # since when they have been there
        self.stepped_at = None   # when she last stepped sideways
        self.way = (0, None)  # which way she is walking (-1, 0, 1), and since when
        self.back = 0         # how far she has gone back against that way (a turn once it reaches TURN_PX)

    @staticmethod
    def hold(at, lo, hi, size, limit, spare, head_first=False):
        """Along one axis: the start nearest ``at`` that keeps lo..hi on screen with ``spare`` to spare. When
        that won't fit: her head at the top edge (head_first), or her middle in the middle."""
        if hi - lo + 1 <= size - 2 * spare:      # lo..hi are rows/columns she takes up, both ends included
            at = min(at, lo - spare)
            at = max(at, hi + spare - size + 1)
        else:
            at = lo if head_first else (lo + hi) // 2 - size // 2
        return max(0, min(limit, at))

    def view(self, clock, her, thing, size, room):
        """Where the view starts now. ``her`` is (left, top, right, feet): her reach either side of her feet,
        her tallest pose with a clear row over her ears, and her feet; ``thing`` is her ball or toy mouse to
        keep in view while she plays, or None; ``size`` the screen and ``room`` the room."""
        (w, h), (rw, rh) = size, room
        left, top, right, feet = her
        mid = (left + right) // 2
        if self.at is not None and clock == self.clock:
            return self.at                          # asked twice for the same moment (two previews): no move
        limit = (max(0, rw - w), max(0, rh - h))
        floor = feet + (self.FLOOR if rh > h else 1)
        fresh = self.at is None or not 0 <= clock - self.clock <= self.FRESH_MS
        missed = 1 if fresh else max(1, round((clock - self.clock) / self.FRAME_MS))   # frames since it was last asked
        frames = min(2, missed)                     # a late frame's glide catches up one; a slow preview's keep-up all
        if fresh:
            self.at, self.turned = (mid - w // 2, floor - h + 1), {}   # her in the middle; refined below
            self.feet, self.still, self.stepped_at, self.way, self.back = None, clock, None, (0, None), 0
        stepped = 0 if self.feet is None else mid - self.feet[0]   # how far she moved sideways this frame
        if stepped:
            self.stepped_at = clock
            if self.way[0] == 0 or stepped * self.way[0] > 0:  # on her way (or setting off)
                self.back = 0
                if self.way[0] == 0:
                    self.way = (1 if stepped > 0 else -1, clock)
            else:                                   # back against her way: a turn only after TURN_PX
                self.back += abs(stepped)
                if self.back >= self.TURN_PX:
                    self.way, self.back = (1 if stepped > 0 else -1, clock), 0
        if self.feet != (mid, feet):
            self.feet, self.still = (mid, feet), clock
        walking = self.stepped_at is not None and clock - self.stepped_at <= self.WALK_MS
        between = walking and not stepped           # her feet are still between two strides
        if not walking and self.way[0]:
            self.way, self.back = (0, None), 0      # she stopped: no more looking ahead until she walks again
        settled = not fresh and clock - self.still >= self.STILL_MS and thing is None
        way, since = self.way
        lead = way * self.LEAD if walking and since is not None and clock - since >= self.LEAD_MS else 0
        aim = mid + lead - w // 2
        self.clock = clock
        at = list(self.at)
        # sideways: within ZONE of the aim (none once she has settled), and her ball too if both fit
        zone = 0 if settled else self.ZONE
        goal_x = max(aim - zone, min(aim + zone, at[0]))
        # she has stopped: it stays put until she settles (never pans out to finish its look ahead, then back)
        if not walking and not settled:
            goal_x = at[0]
        if thing is not None:
            lo, hi = min(left, thing[0] - self.BALL_REACH), max(right, thing[0] + self.BALL_REACH)
            if hi - lo + 1 <= w - 2 * self.MARGIN[0]:
                goal_x = self.hold(goal_x, lo, hi, w, limit[0], self.MARGIN[0])
        goals = (max(0, min(limit[0], goal_x)), self.hold(at[1], top, floor, h, limit[1], 0, head_first=True))
        if fresh:
            self.at = goals
            return self.at
        for a, (size_a, near, far) in enumerate(((w, left, right), (h, top, feet + 1))):
            d = goals[a] - at[a]
            step_way = (d > 0) - (d < 0)
            last = self.turned.get(a)
            back = last and last[0] == -step_way and clock - last[1] < self.TURN_MS
            if a == 0 and stepped:                  # she stepped: it goes with her and CATCH more, so she eases
                go = d * stepped > 0 and not back      # back a pixel a step; never against her step
                moved = at[a] + (step_way * min(abs(d), abs(stepped) + self.CATCH) if go else 0)
            elif a == 0 and between:                # between her strides it holds (she'd drift back while still)
                moved = at[a]
            else:
                step = 0 if back else (abs(d) if abs(d) <= self.GLIDE and not settled else min(abs(d), self.GLIDE * frames))
                moved = at[a] + step_way * step
            if far - near < size_a:                 # all of her (and a row of floor) stays on screen, whatever
                keep = max(far - size_a + 1, min(near, moved))
                moved = at[a] + max(-self.RUSH[a] * missed, min(self.RUSH[a] * missed, keep - at[a]))
            moved = max(0, min(limit[a], moved))
            if moved != at[a]:
                self.turned[a] = ((moved > at[a]) - (moved < at[a]), clock)
            at[a] = moved
        self.at = (at[0], at[1])
        return self.at


def playdate_most() -> int:
    from bongo.playdates import MAX_GUESTS
    return MAX_GUESTS


def banner_rows(t, life):
    """How many of the banner's seven rows are on screen ``t`` ms into its ``life``."""
    return round(7 * max(0.0, min(1.0, t / BANNER_SLIDE_MS, (life - t) / BANNER_SLIDE_MS)))


NIGHT_ZZZ = (120, 140, 210)   # her Zs in the dark (scenes.py lights_out and waking use the same)


class _Scene(Style):
    fps = 20
    MODE: tuple[str, ...] = ()
    defaults = {"place": "house"}                    # where she lives: the house, or one of places.PLACES
    choices = {"place": places.CHOICES}
    basic = ("place",)

    def setup(self):
        self.art = None
        if missing(self.ctx.pet.kind):                  # (a checkout without its art)
            return
        self.place = places.get(self.settings["place"])
        # her own home is furnished as the Decor card says; to the eight places she takes her chosen bed, bowl and
        # toy (council 30 Nov); a bigger room keeps its own furniture
        mine = getattr(self.ctx.pet, "decor", ())
        visiting = self.settings["place"] in places.PLACES and decor.available()
        carried = decor.travelling(mine) if visiting else ()
        self.art = load(self.ctx.pet.kind, self.ctx.pet.coat, wearing(self.ctx.pet, self.ctx.now().date()),
                        mine if not self.place else tuple((s, v) for s, v in carried if s == "toy"))
        # a bigger room has its own size, bed, bowl and floor; her own home and the places all have the front-floor one
        self.stage = stage_for(self.art, self.place)
        day, empty, night = places.rooms(self.settings["place"]) if self.place else (self.art.room, self.art.empty, self.art.night)
        if any(s in ("bed", "bowl") for s, _ in carried):   # a place with her own bed or bowl in it
            key, kind = self.settings["place"], self.ctx.pet.kind
            day, empty, base = decor.place_rooms(key, kind, carried)
            night = lit_night(base, self.place.light)
        self.rooms = {"day": day, "empty": empty, "night": night}
        if hasattr(self.place, "floor_pieces"):   # a bigger room: its bowl's own outline, full or empty
            full, empty = self.place.floor_pieces(True), self.place.floor_pieces(False)
            self.pieces = {"day": full, "night": full, "empty": empty}
        elif any(s in ("bed", "bowl") for s, _ in carried):
            self.pieces = dict.fromkeys(("day", "night", "empty"),
                                        floor_pieces(decor.place_pieces(self.settings["place"], self.ctx.pet.kind, carried)))
        else:
            self.pieces = dict.fromkeys(("day", "night", "empty"), (self.place or self.art).pieces)
        self.timeline = record_loop(self.art, self.modes(), self.ctx.pet.name, self.stage)   # seamless: scenes link up
        self.starts, t = [], 0.0
        for shot, _ in self.timeline:
            self.starts.append(t)
            t += shot.ms
        self.total = t
        self.lives = lifetimes(self.timeline, self.starts, self.total)
        self.camera, self.last_view = Camera(), None
        self.surround = rooms.surround(self.settings["place"])   # a medium room's floor beyond it (None: dark)
        self.touching = {}   # "ball" / "toy" -> whether it is in front of her, while it touches her (things)
        frames = [f for a in self.art.animations.values() for f in a]   # her widest reach from her feet and her
        self.reach = (max(max(-f.dx, f.dx + f.image.width) for f in frames),   # tallest pose: the view keeps room
                      max(max(f.image.height, -f.dy) for f in frames))         # for them, so it doesn't follow her legs

    def modes(self):
        return list(self.MODE)

    def beyond(self, at, shot=None):
        """The floor or lawn round a medium room on a panel wider or taller than it, for the view whose top-left corner
        is ``at`` in the room: panel-sized, lit as the room is this frame (``shot``: its light, fading as the room
        does; None: by day). None where there is none (dark), or when the room fills the panel."""
        if getattr(self, "surround", None) is None or (self.ctx.width <= self.stage.w and self.ctx.height <= self.stage.h):
            return None
        box = (at[0], at[1], at[0] + self.ctx.width, at[1] + self.ctx.height)
        pic = self.surround[shot.room if shot is not None else "day"].crop(box)
        if shot is not None and shot.fade:
            pic = Image.blend(self.surround[shot.fade[0]].crop(box), pic, shot.fade[1])
        return pic

    def room(self, which, clock):
        """The room ("day", "empty", "night") at this moment, with the place's floor things moving."""
        img = self.rooms[which]
        if self.place:
            img = img.copy()
            self.place.back(img, clock, which)
        return img

    def render(self, now):
        if self.art is None:
            return no_art(self.ctx.width, self.ctx.height, self.ctx.fonts)
        visit = self.playdate(now)               # a playdate: visitors here, or this pet out (playdate.py)
        if visit is not None:
            return visit
        clock = now.timestamp() * 1000          # the place's moving things run on this, never restarting
        t, k = self.locate(now, clock)
        shot = self.timeline[k][0]
        art = self.art
        img = self.room(shot.room, clock).convert("RGBA")
        if shot.fade:   # the room changing: lights going out or up, the bowl filling or emptying
            img = Image.blend(self.room(shot.fade[0], clock).convert("RGBA"), img, shot.fade[1])
        big = (self.stage.w, self.stage.h) != (W, H)
        frame = art.animations[shot.tag][shot.index]
        depth = self.stage.scale(ground(shot))
        if depth < 1:   # further back, smaller (whole rows of height, through her feet)
            frame = art.at_depth(frame, self.stage.rows(art.ref_height, ground(shot)))
        lit = 1.0
        if shot.fade and "night" in (shot.fade[0], shot.room):   # her ball dims with the light
            lit = 1 - shot.fade[1] if shot.room == "night" else shot.fade[1]
        self.before = self.timeline[k - 1][0] if k > 0 else None   # (a toy only moves on from its resting frame
        self.clock = clock                                          #  while it moves: toy_frame)
        self.draw_scene(img, shot, frame, lit)
        if self.place:   # what moves over her: snow, fireflies, leaves (crossing over as the lights change)
            img = img.convert("RGB")
            if shot.fade and "night" in (shot.fade[0], shot.room):
                dark = shot.fade[1] if shot.room == "night" else 1 - shot.fade[1]
                lit, unlit = img.copy(), img.copy()
                self.place.front(lit, clock, False)
                self.place.front(unlit, clock, True)
                img = Image.blend(lit, unlit, dark)
            else:
                self.place.front(img, clock, shot.room == "night")
        draw = ImageDraw.Draw(img)
        w, h = min(self.ctx.width, img.width), min(self.ctx.height, img.height)
        feet = shot.cat
        # a banner pushes her down as it slides in, so her face stays under it
        above = 1 + max((banner_rows(t - began, ended - began) for item, began, ended in self.lives[k] if item[0] == "banner"), default=0)
        if any(item[0] == "zzz" for item, _, _ in self.lives[k]):
            above = max(above, 4)                     # room for a Z to rise
        tall = max(frame.image.height, -frame.dy)   # her top row in this frame, counted up from her feet
        if big:   # the room is bigger than the screen: the camera follows her (Camera)
            thing = None
            if self.timeline[k][1] in PLAY:
                for it in (shot.ball, shot.toy and shot.toy[1:3]):
                    if it and abs(it[1] - shot.cat[1]) < 16 and 0 <= it[0] < img.width:
                        thing = (round(it[0]), round(it[1]))
                        break
            cx, cy = round(feet[0]), round(feet[1])
            side, tallest = self.reach
            her = (cx - side, cy - tallest - 1, cx + side, cy)   # room for her tallest pose and a clear row (banners and
            #   Zs fit in that room: test_pet_rooms checks; going by them would make the view hop as a banner comes up)
            self.last_view = self.camera.view(clock, her, thing, (w, h), img.size)
            view = (*self.last_view, w, h)
        else:
            view = (*window(w, h, feet, tall, above, img.size), w, h)   # the part of the room on screen: she is in it
            self.last_view = view[:2]
        for item, began, ended in self.lives[k]:
            if item[0] == "zzz" and self.place:   # Zs that show up on a pale floor, changing with the light
                dark = 1.0 if shot.room == "night" else 0.0
                if shot.fade and "night" in (shot.fade[0], shot.room):
                    dark = shot.fade[1] if shot.room == "night" else 1 - shot.fade[1]
                item = ("zzz", tuple(round(a + (b - a) * dark) for a, b in zip(self.place.zzz, NIGHT_ZZZ)))
            overlay(draw, item, t - began, shot, ended - began, view, round(art.tuning.get("head", CAT_HEAD) * depth))
        if big:
            x0, y0 = self.last_view
            return on_panel(img.convert("RGB").crop((x0, y0, x0 + w, y0 + h)), self.ctx.width, self.ctx.height,
                            self.beyond((x0, y0), shot))
        return fit(img.convert("RGB"), self.ctx.width, self.ctx.height, feet, tall, above)

    # -- playdates (bongo/playdates.py arranges them; playdate.py plans and draws them) ----------------------------
    def visits(self) -> dict | None:
        """What the household's playdates are doing now (never for a dashboard preview: that shows her own home)."""
        if self.ctx.preview:
            return None
        from bongo import playdates as household
        service = household.current()
        return service.view() if service is not None else None

    def playdate(self, now):
        """The screen during a playdate, or None for her own life as usual."""
        v = self.visits()
        pd = getattr(self, "pd", None)
        if v is None:
            self.pd = None
            return None
        clock = now.timestamp() * 1000
        if v["away"]:
            self.pd = None
            return self.away_frame(now, clock, v["away"])
        leaving = {peer for peer, _, _ in v["leaving"]} - {g["id"] for g in v["guests"]}   # (back again: here)
        walking_out = pd is not None and pd.kind == "visit" and any(
            (a.leaving and clock <= a.end) or (k in leaving and not a.leaving) for k, a in pd.actors.items())
        self.walked_out(service_of(), leaving, pd, clock)
        if v["guests"] or walking_out:
            return self.visit_frame(now, clock, v["guests"], leaving)
        home = v.get("home_at")
        if home is not None and 0 <= clock - home * 1000 < playdate.HOME_MS + 4000:
            if pd is None or pd.kind != ("home", home):
                pd = self.pd = self.new_playdate(("home", home))
                pd.homecoming(home * 1000, "host")
            return self.show_playdate(pd, clock)
        self.pd = None
        return None

    @staticmethod
    def walked_out(service, leaving, pd, clock) -> None:
        """Tells the household which visitors going home are out of this screen's door (or were never in its room),
        so it forgets them then, not while one is still walking out (bongo/playdates.py ``walked_out``)."""
        if service is None or not hasattr(service, "walked_out"):
            return
        for peer in leaving:
            a = pd.actors.get(peer) if pd is not None and pd.kind == "visit" else None
            if a is None or (a.leaving and clock > a.end and (pd.job is None or pd.job.kind != "replan")):
                service.walked_out(peer)

    def new_playdate(self, kind):
        pd = playdate.Playdate(self.art, self.stage, self.place, (self.ctx.width, self.ctx.height), self.pieces["day"])
        pd.kind = kind
        self.camera = Camera()
        return pd

    def visit_frame(self, now, clock, guests, leaving):
        pd = getattr(self, "pd", None)
        if pd is None or pd.kind != "visit":
            pd = self.pd = self.new_playdate("visit")
            pd.roster_key = None
            spot = self.stage.centre
            try:                                       # she starts where her own life has her (on the floor)
                t, k = self.locate(now, clock)
                shot = self.timeline[k][0]
                if not shot.perch and not pd.floor.blocked(*shot.cat):
                    spot = tuple(shot.cat)
            except Exception:   # noqa: BLE001 - any trouble: the middle of the floor
                pass
            from .scenes import Shot
            pd.actors["host"].shots = [(clock, Shot("meow_sit", 0, spot, None, "day", (), 1.0), 1)]
        roster = [("host", self.art)] + [(g["id"], playdate.guest_art(g["pet"]["kind"], g["pet"].get("coat", ""),
                                                                      tuple(g["pet"].get("outfit") or ())))
                                         for g in guests[:playdate_most()]]
        waving = {g["id"] for g in guests if g.get("wave")}
        key = (tuple(k for k, _ in roster), tuple(sorted(waving)), tuple(sorted(leaving & set(pd.actors))))
        replanning = pd.job is not None and pd.job.kind == "replan"
        if key != pd.roster_key or (not replanning and (clock > pd.until + 5000 or clock < pd.since - 1000
                                                        or (pd.retry_at is not None and clock >= pd.retry_at))):
            # (a new roster; or back after a long time off screen, or the clock set back: planned afresh from a
            #  moment on, never every round that was missed; planned a slice a frame, so no frame waits for it)
            pd.roster_key = key
            pd.request(clock, roster, waving, leaving & set(pd.actors))
        pd.keep_up(clock, [k for k, _ in roster])
        return self.show_playdate(pd, clock)

    def show_playdate(self, pd, clock):
        """One frame of a playdate (or a homecoming): drawn in the whole room, then the part on screen."""
        room = self.room("day", clock)
        img, seen = pd.frame(room, clock, playdate.ball_of(self.art, self.stage))
        w, h = min(self.ctx.width, img.width), min(self.ctx.height, img.height)
        if (w, h) != img.size:
            her = pd.group(seen, w, h)
            if her is None:
                view = (*window(w, h, None, room=img.size), w, h)
            else:
                view = (*self.camera.view(clock, her, None, (w, h), img.size), w, h)
        else:
            view = (0, 0, w, h)
        self.last_view = view[:2]
        pd.overlays(img, clock, seen, view)
        if self.place:
            img = img.convert("RGB")
            self.place.front(img, clock, False)
        x0, y0 = view[:2]
        return on_panel(img.convert("RGB").crop((x0, y0, x0 + w, y0 + h)), self.ctx.width, self.ctx.height,
                        self.beyond((x0, y0)))

    def away_frame(self, now, clock, matrix):
        """Her home while she's out: empty, the Sign on the wall, and now and then a banner saying where she is."""
        room = playdate.away_room(self.room("day", clock))
        w, h = min(self.ctx.width, room.width), min(self.ctx.height, room.height)
        x0 = max(0, room.width - w)                    # towards the door, where the Sign hangs
        view = (x0, 0, w, h)
        draw = ImageDraw.Draw(room)
        words = "".join(c for c in f"{self.ctx.pet.name} is at {matrix}".upper() if c in FONT)[:28]
        life = BANNER_SLIDE_MS * 2 + (w + len(words) * 4) / 12 * 1000
        t = clock % (life + 12000)
        if t < life:
            from .scenes import Shot
            below = playdate.sign_spot(room.size)[1] + playdate.pieces()["sign"].height + 1   # (under the Sign)
            overlay(draw, ("banner", words), t, Shot("meow_sit", 0, (0, 0), None, "day", (), 1.0), life, (x0, below, w, h))
        self.last_view = view[:2]
        return on_panel(room.convert("RGB").crop((x0, 0, x0 + w, h)), self.ctx.width, self.ctx.height, self.beyond((x0, 0)))

    def locate(self, now, clock):
        """Where the loop is at this moment: (ms on the loop's clock, which shot)."""
        t = clock % self.total
        return t, bisect.bisect_right(self.starts, t) - 1

    def things(self, shot, frame, lit) -> list:
        """What is drawn over the room this frame, as (depth key, tie order, draw(img), what: "piece", "her" or
        "toy" with the box it covers): the floor's pieces (copied
        back from the room as drawn, so they are lit as it is), her, her ball and her toy, by the lowest row of each
        (hers: one above her ground row, ``ground``). Ties: a piece, then her, then a toy. Up on a piece she is
        just in front of it. A toy touching her goes with her: her key, and the side of her it was on when they
        met (her ball in front of her only while she is further back up the front floor, a toy only while she sits
        over it; one well behind her, behind) until they part, so it never flips from one side of her to the other
        while they touch; one she is playing with (not well behind her) is her size too. Toys shrink with depth as she does, about their ground point; on the front rows
        they are as drawn."""
        art, stage, row = self.art, self.stage, ground(shot)
        x, y = math.floor(shot.cat[0] + 0.5) + frame.dx, math.floor(shot.cat[1] + 0.5) + frame.dy
        her = math.floor(row + 0.5) - 1 + (0.5 if shot.perch else 0)
        out = [(key, 0, lambda img, px=px, py=py, mask=mask: img.paste(
                    self.bare.crop((px, py, px + mask.width, py + mask.height)), (px, py), mask), ("piece", name))
               for key, px, py, mask, name in self.pieces[shot.room] if name != shot.perch]
        body = frame.image.getbbox() or (0, 0, 0, 0)
        body = (x + body[0], y + body[1], x + body[2], y + body[3])
        out.append((her, 1, lambda img: _paste(img, frame.image, x, y), ("her", body)))

        def toy(what, pic, ox, oy, tx, ty, over, snap, flip=False, bite=0, dim=1.0):
            """``pic`` with its top left at (``ox``, ``oy``) from the toy's point (``tx``, ``ty``: whole pixels by
            ``snap``), shrunk about the middle of its lowest row (which stays where it is) by the depth of that row
            (or of hers, while she plays with it)."""
            if pic.getbbox() is None:                                 # a blank picture (a frame with nothing in it): nothing to draw
                self.touching.pop(what, None)
                return
            lowest = snap(ty) + oy + pic.getbbox()[3] - 1           # its lowest row, as drawn full size

            def placed(on):
                small = at_size(pic, round(pic.height * stage.scale(on)), art.sized)
                k = small.height / pic.height
                left = snap(tx) + round(ox * k + (pic.width * k - small.width) / 2)
                return small, k, left, lowest + 1 - (small.getbbox() or (0, 0, 0, small.height))[3]
            small, k, left, top = placed(lowest + 1)
            box = small.getbbox() or (0, 0, 0, 0)
            touching = (left + box[0] < body[2] and body[0] < left + box[2] and top + box[1] < body[3]
                        and body[1] < top + box[3])
            held = touching and lowest + 1 >= row - 4          # touching her, not well behind her: hers to play with
            if held:
                small, k, left, top = placed(row)
            if touching:   # the side it touched her on, kept until they part (frames come in order)
                over = self.touching.setdefault(what, over and held)
            else:
                self.touching.pop(what, None)
            if flip:
                small = small.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            if dim < 1:
                small = small.copy()
                small.putalpha(small.getchannel("A").point(lambda a: int(a * dim)))
            if bite:   # eaten from the end nearest her (the left, as she faces right)
                cut = min(round(bite * k), small.width - 1)
                small, left = small.crop((cut, 0, small.width, small.height)), left + cut
            key, order = (her, 2 if over else 0.5) if touching else (lowest, 2)
            box = small.getbbox() or (0, 0, 0, 0)
            out.append((key, order, lambda img: _paste(img, small, left, top),
                        ("toy", (left + box[0], top + box[1], left + box[2], top + box[3]))))

        before = getattr(self, "before", None)
        if shot.ball:
            over = stage.front and math.floor(shot.cat[1] + 0.5) < math.floor(shot.ball[1] + 0.5)   # (rows as drawn)
            moving = bool(before and before.ball and tuple(before.ball) != tuple(shot.ball))
            pic, fx, fy = toy_frame(art.toy, art.ball, moving, shot.ball[0], getattr(self, "clock", 0))
            toy("ball", pic, art.ball_at[0] + fx, art.ball_at[1] + fy, *shot.ball, over, int, dim=lit)
        if shot.toy and shot.toy[0] in art.toys:
            name, tx, ty, flipped, bitten = shot.toy
            pic, dx, dy = art.toys[name]
            moving = bool(before and before.toy and before.toy[0] == name and tuple(before.toy[1:3]) != (tx, ty)
                          and not bitten)
            pic, fx, fy = toy_frame(name, pic, moving, tx, getattr(self, "clock", 0))
            toy("toy", pic, dx + fx, dy + fy, tx, ty, shot.tag in ("meow_sit", "wash_sit"), lambda v: int(round(v)),
                flipped, bitten)
        return out

    def draw_scene(self, img, shot, frame, lit):
        """Everything over the room, back to front: one sort of ``things``."""
        self.bare = img.copy()   # the room as it is this frame, without her: what's in front of her comes from it
        for _, _, draw, _ in sorted(self.things(shot, frame, lit), key=lambda d: d[:2]):
            draw(img)


def toy_frame(name: str, rest, moving: bool, x: float, clock: float) -> tuple:
    """(picture, dx, dy) of toy ``name`` this frame. Still (``rest``, its resting picture) unless it is moving
    (24 Nov: toys don't move unless they're played with): then a ball or yarn rolls (its frame follows how
    far it has gone) and anything else wiggles. (dx, dy): from the resting picture's top left."""
    if not moving:
        return rest, 0, 0
    frames = decor.frames(name)
    if len(frames) < 2:
        return rest, 0, 0
    k = int(abs(x)) // 2 if decor.mode(name) == "roll" else int(clock // 200)
    return frames[k % len(frames)]


def ground(shot) -> float:
    """The floor row she stands on, for her size and her place in the draw order: her feet row, or up on a piece
    the row that piece stands on (blended over a jump: scenes.Script.jump_to), so climbing never shrinks her."""
    return shot.cat[1] if shot.ground is None else shot.ground


def _paste(img, pic, x, y):
    layer = Image.new("RGBA", img.size)
    layer.paste(pic, (x, y), pic)
    img.alpha_composite(layer)


def mode_style(mode: str) -> type:
    doc = (MODES[mode].__doc__ or "").strip()
    return type(mode.title().replace("_", ""), (_Scene,), {"MODE": (mode,), "__doc__": doc or f"The pet {mode.replace('_', ' ')}."})


DAYTIME = ["idle", "eating", "washing", "playing", "scratching", "napping", "waking", "zoomies",
           "asking", "begging", "grumpy", "name_tag", "toy"]


class Life(_Scene):
    """Her day: the ticked modes one after another, in an order that changes each day."""
    defaults = {**_Scene.defaults, "modes": DAYTIME, "free_roaming": True}   # (in the places that allow it: rooms.py)
    choices = {**_Scene.choices, "modes": list(MODES)}
    basic = ("place", "modes")

    def setup(self):
        super().setup()
        self.roamer, self.window = None, None
        if self.art is not None and self.settings["free_roaming"] and getattr(self.place, "roams", False):
            self.roamer = roam.roamer(self.art, self.settings["place"], self.place, self.ctx.pet, self.ctx.now())
            self.began = {}

    def locate(self, now, clock):
        """Free-roaming: there is no loop. Her last few actions are the timeline, on the real clock."""
        if self.roamer is None:
            return super().locate(now, clock)
        now = roam.like(now, self.roamer.clock)
        if (self.roamer.recent and now < self.roamer.recent[0][0]) or now - self.roamer.clock > roam.AWAY:
            # the clock went back, or on far past where she was (a picture asked for days later): she starts afresh
            # from the time of day, never living through the gap action by action
            self.roamer = roam.roamer(self.art, self.settings["place"], self.place, self.ctx.pet, now)
        around = self.roamer.around(now)
        if around is not self.window:
            self.window = around
            self.timeline, self.starts = [], []
            for began, shots, what in around:
                at = roam.like(began, now).timestamp() * 1000
                for shot in shots:
                    self.timeline.append((shot, what))
                    self.starts.append(at)
                    at += shot.ms
            self.total = at
            self.lives = lifetimes(self.timeline, self.starts, self.total, loop=False)
            for k, items in enumerate(self.lives):     # what was already up when this window began keeps its age
                for j, (item, start, end) in enumerate(items):
                    if start == self.starts[0] and self.began.get(item, start) < start:
                        items[j] = (item, self.began[item], end)
            self.began = {item: start for items in self.lives for item, start, _ in items}
        return clock, max(0, min(len(self.starts) - 1, bisect.bisect_right(self.starts, clock) - 1))


    def modes(self):
        picked = [m for m in self.settings["modes"] if m in MODES] or ["idle"]
        day = self.ctx.now().date().isoformat()
        return sorted(picked, key=lambda m: hashlib.sha256(f"{day}{m}".encode()).digest())


def service_of():
    """The household's playdates (bongo/playdates.py), if this Matrix runs them."""
    from bongo import playdates as household
    return household.current()


def away_now(ctx) -> bool:
    """This Matrix's pet is out at a playdate (so it can't wander across this one's screens)."""
    if ctx.preview:
        return False
    from bongo import playdates as household
    service = household.current()
    return bool(service is not None and service.view()["away"])


class Wander(Style):
    """Overlay: the cat walks across whatever is playing, right to left or left to right."""
    fps = 20
    defaults = {"direction": "both", "floor": 0}
    limits = {"floor": (0, 64)}
    choices = {"direction": ["both", "right", "left"]}

    def setup(self):
        self.art = None if missing(self.ctx.pet.kind) else \
            load(self.ctx.pet.kind, self.ctx.pet.coat, wearing(self.ctx.pet, self.ctx.now().date()))

    def render(self, now):
        w, h = self.ctx.width, self.ctx.height
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        if self.art is None or away_now(self.ctx):
            return img
        path = w + 32                                   # off one edge to off the other
        gait = self.art.tuning.get("gait", {}).get("walk_right")
        if gait:   # pose and position from one frame count: she only moves when her legs do (no glide at 20 fps)
            anim = self.art.animations["walk_right"]
            per_cycle, cycle = sum(gait), sum(f.ms for f in anim)
            seconds = path / per_cycle * cycle / 1000
        else:
            seconds = path / STRIDE["walk_right"] / 10      # walk cycle: about 10 px a second
        lap = int(now.timestamp() // seconds)
        rightwards = {"right": True, "left": False}.get(self.settings["direction"], lap % 2 == 0)
        anim = self.art.animations["walk_right" if rightwards else "walk_left"]
        if gait:
            n = int((now.timestamp() % seconds) * 1000 // (cycle / len(anim)))
            i = n % len(anim)
            step = (n // len(anim)) * per_cycle + sum(gait[1:i + 1])
            x = -16 + step if rightwards else w + 16 - step
        else:      # no gait for this pet (the bunny): the walk glides as it always has
            progress = (now.timestamp() % seconds) / seconds
            x = -16 + progress * path if rightwards else w + 16 - progress * path
            cycle = sum(f.ms for f in anim)
            t, i = (now.timestamp() * 1000) % cycle, 0
            while t >= anim[i].ms:
                t -= anim[i].ms
                i += 1
        frame = anim[i]
        feet = h - self.settings["floor"]  # paws on the bottom row (art: lowest pixel = feet - 1)
        img.paste(frame.image, (int(x) + frame.dx, feet + frame.dy), frame.image)
        return img
