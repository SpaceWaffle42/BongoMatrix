"""PIN pairing for the dashboard, as in v2: the panel shows a PIN, the browser types it in.

Paired browsers get a long random token in a cookie; only its SHA-256 is stored. Five wrong PINs
from one address stop that address trying for a minute (nobody else: a stranger on the network can't
lock the owner out). After GUESSES wrong PINs in all, from anywhere, a new PIN is drawn and the panel
shows it. A new PIN is drawn after every successful pairing.

Asking for the PIN needs no pairing (how else would a first browser get in?), so anything on the
network can ask. It can't keep the panel covered that way: one showing lasts PIN_MOST at the most
however often it's asked for, and each showing that ends with nobody pairing makes strangers wait
longer before the next (REST_SECONDS, doubling up to REST_MOST). A paired browser never waits.

A full Matrix (MAX_DEVICES phones and browsers) need not lock a new one out. The right PIN there pairs nothing, but
gives that browser (and only it: a random ticket in its own cookie, of which only the hash is kept) SWAP_SECONDS to
choose to remove the device used least recently, which it is shown (name, when paired, when last seen). Choosing
puts a second, fresh code on the panel, with that device's name ("REMOVE? Alex's phone 123 456"), for CODE_SECONDS;
typed in by the same browser, that device goes and the new one is paired in one write (``replace``). A wrong code
removes nothing and counts against the address as a wrong PIN does; CODE_GUESSES wrong ones void the code. One such
ticket at a time: a newer right PIN at a full Matrix ends the older one, so two new browsers can never both get in
past the limit or remove two devices. A paired browser asking for the PIN, or removing that device in Settings, ends it
too. The right PIN at a full Matrix pairs nobody, so that showing counts as one nobody paired from (REST_SECONDS):
only a completed removal resets the wait.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import secrets
import threading
import time
from pathlib import Path

from PIL import Image

from bongo import durable

log = logging.getLogger("bongo.pairing")

MAX_DEVICES = 8                      # phones and browsers
MAX_PEERS = 8                        # other Matrixes linked for playdates: their own places, never a phone's
PENDING_SECONDS = 600                # a Matrix that paired with the PIN but never finished linking: dropped after this
STALE_DAYS = 60                      # a linked Matrix not heard from this long gives up its place when one is needed
SEEN_RETRY = 300                     # s before a failed "last seen" write is tried again
PIN_SECONDS = 120
PIN_MOST = 300                       # one showing, however many times it is asked for again
REST_SECONDS, REST_MOST = 30, 3600   # between showings nobody paired from: 30 s, doubling each time, to an hour
FORGET_SECONDS = 6 * 3600            # ...counted afresh once the panel has been left alone this long
                                     # (all of it is forgotten when the display restarts: an owner is never shut out)
LOCK_AFTER, LOCK_SECONDS = 5, 60     # wrong PINs from one address, and how long that address then waits
GUESSES = 20                         # wrong PINs at one PIN, from all addresses together, before a new one is drawn
SWAP_SECONDS = 600                   # after the right PIN at a full Matrix: this long to remove a device to make room
CODE_SECONDS = 120                   # the code that confirms the removal is on the panel this long
CODE_SHOWS = 3                       # codes one such browser may put on the panel
CODE_GUESSES = 5                     # wrong codes at one code, from anyone, before it is voided (show a new one)


_LONG_AGO = "1970-01-01T00:00:00+00:00"


def _stamp(value) -> str:
    """A stored time as ISO text with a time zone. Anything else is long ago (it is simply noted again)."""
    try:
        when = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return _LONG_AGO
    return value if when.tzinfo else when.replace(tzinfo=dt.timezone.utc).isoformat(timespec="seconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _when(stamp: str) -> dt.datetime:
    return dt.datetime.fromisoformat(stamp)


class Full(PermissionError):
    """The right PIN at a Matrix with MAX_DEVICES paired: nothing was paired, but the browser that typed it may remove
    ``offer`` (the device used least recently: its name, when paired, when last seen) to make room, with ``ticket``
    (its cookie, good for SWAP_SECONDS) and the code the panel then shows (``Pairing.show_code``, ``Pairing.replace``)."""

    def __init__(self, message: str, offer: dict, ticket: str):
        super().__init__(message)
        self.offer, self.ticket = offer, ticket


class CodeShowing(PermissionError):
    """A browser that isn't paired asked for the PIN while a code to remove a device is on the panel."""


class Pairing:
    def __init__(self, path: Path, clock=time.time):
        self.path, self.clock = Path(path), clock
        self._lock = threading.Lock()
        self.pin = self._new_pin()
        self.showing_until = 0.0
        self.shown_at = 0.0     # when this showing began (it can be kept up, but only to shown_at + PIN_MOST)
        self.wasted = 0         # showings in a row that ended with nobody pairing
        self.rest_until = 0.0   # ...and so when a browser that isn't paired may next ask
        self.wrong: dict[str, list] = {}   # address -> [wrong PINs in a row, when it may try again]
        self.guessed = 0                    # wrong PINs at the one showing now, from anyone
        self._stamp_after = 0.0             # a "last seen" write that failed (card full) isn't tried again before this
        self.swap: dict | None = None       # a browser at a full Matrix making room for itself (``Full``), or None

    @staticmethod
    def _new_pin() -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    @staticmethod
    def _phones(devices: list) -> list:
        """The phones and browsers among ``devices`` (another Matrix linked for playdates has a place of its own)."""
        return [d for d in devices if d.get("scope") != "matrix"]

    # -- stored devices ------------------------------------------------------------------
    def devices(self) -> list[dict]:
        """The paired devices. A file that isn't a list of devices (hand-edited, or from some other build) is read as
        none paired, so pairing again is always possible; a time that can't be read counts as long ago."""
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [{**d, "paired": _stamp(d.get("paired")), "seen": _stamp(d.get("seen"))} for d in raw
                if isinstance(d, dict) and isinstance(d.get("id"), str) and isinstance(d.get("hash"), str)]

    def _save(self, devices: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        durable.write_text(self.path, json.dumps(devices, indent=2), 0o600)

    # -- the flow ------------------------------------------------------------------------
    def show_pin(self, paired: bool = True) -> float:
        """Put a PIN on the panel for PIN_SECONDS. A fresh PIN each time it appears; pressing
        again while it's up just keeps it there (to PIN_MOST in all), so nobody can swap it under
        someone typing. Returns 0, or the seconds a browser that isn't ``paired`` must wait first:
        the panel isn't anyone's to cover for as long as they like.

        While a code to remove a device is up (``show_code``), a browser that isn't paired is refused (CodeShowing); a
        paired one ends that removal (its code and ticket) and the PIN shows: the panel never shows both at once."""
        with self._lock:
            now = self.clock()
            if self.swap is not None:
                if self.swap["code"] and now < self.swap["code_until"] and not paired:
                    raise CodeShowing("The panel is showing a code for removing a device just now. Try again in a couple of minutes.")
                if paired:
                    self.swap = None
                    log.info("a paired browser asked for the PIN: the pending device removal ended")
            if not self.showing:
                if self.showing_until:                       # the last showing ran out with nobody pairing
                    ended = self.showing_until
                    self.wasted = 1 if now - ended > FORGET_SECONDS else self.wasted + 1
                    self.showing_until = 0.0
                    self.rest_until = ended + min(REST_MOST, REST_SECONDS * 2 ** (self.wasted - 1))
                if not paired and now < self.rest_until:
                    return self.rest_until - now
                if now - self.rest_until > FORGET_SECONDS:
                    self.wasted = 0
                self.pin, self.shown_at, self.guessed = self._new_pin(), now, 0
            self.showing_until = max(self.showing_until, min(now + PIN_SECONDS, self.shown_at + PIN_MOST))
            return 0.0

    @property
    def showing(self) -> bool:
        return self.clock() < self.showing_until

    MAX_PEERS = MAX_PEERS

    def pair(self, pin: str, name: str, who: str = "", matrix: bool = False) -> str:
        """Returns a new device token, or raises PermissionError with a readable reason. ``who``: the
        address asking, so its wrong PINs count against it and nobody else. ``matrix``: another Matrix linking
        for playdates (its token is good for the playdate calls only, and it takes a Matrix's place, not a
        phone's; it finishes linking with /api/playdates/peer/join, or is dropped after PENDING_SECONDS)."""
        with self._lock:
            now = self.clock()
            mine = self.wrong.get(who) or [0, 0.0]
            if now < mine[1]:
                raise PermissionError(f"Too many wrong PINs. Try again in {int(mine[1] - now) + 1} s.")
            if not self.showing:  # the PIN only works while it's on the panel
                raise PermissionError("Show a PIN on the panel first, then type it here.")
            if not secrets.compare_digest(str(pin).replace(" ", "").encode(), self.pin.encode()):
                if len(self.wrong) > 200:    # (never grows without end: the ones no longer waiting are forgotten)
                    self.wrong = {k: v for k, v in self.wrong.items() if v[1] > now}
                mine[0] += 1
                self.wrong[who] = mine
                self.guessed += 1
                if self.guessed >= GUESSES:   # enough guesses at this one, whoever made them: the panel shows the next
                    self.pin, self.guessed = self._new_pin(), 0
                if mine[0] >= LOCK_AFTER:
                    mine[0], mine[1] = 0, now + LOCK_SECONDS
                    raise PermissionError(f"Too many wrong PINs. Pairing is paused for {LOCK_SECONDS} s.")
                raise PermissionError(f"That PIN didn't match. {LOCK_AFTER - mine[0]} tries left.")
            devices = self._tidy(self.devices())
            if matrix:
                devices = self._room_for_peer(devices)
            elif len(self._phones(devices)) >= MAX_DEVICES:
                raise self._full(devices, name, who, now)
            token = secrets.token_urlsafe(32)
            stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            devices.append({"id": secrets.token_hex(4), "name": (name or ("Matrix" if matrix else "Browser")).strip()[:40],
                            "hash": _hash(token), "paired": stamp, "seen": stamp,
                            **({"scope": "matrix", "peer": ""} if matrix else {})})
            self._save(devices)
            self.wrong.pop(who, None)
            self.pin, self.showing_until, self.guessed = self._new_pin(), 0.0, 0
            self.wasted, self.rest_until = 0, 0.0
            return token

    # -- a full Matrix: the right PIN, then a code on the panel, removes the device used least recently ------------
    @staticmethod
    def oldest(devices: list) -> dict | None:
        """The phone or browser that would go to make room: the one seen least recently (then the one paired first).
        Not simply the first paired: that is often the owner's own phone, used every day; the one nobody has used
        for longest is the one nobody will miss."""
        phones = Pairing._phones(devices)
        return min(phones, key=lambda d: (_when(d["seen"]), _when(d["paired"]))) if phones else None

    def _full(self, devices: list, name: str, who: str, now: float) -> Full:
        """(Under the lock, the right PIN typed.) The PIN is used up as by a pairing, and this browser alone may make
        room (one browser at a time: any older ticket ends)."""
        target = self.oldest(devices)
        ticket = secrets.token_urlsafe(32)
        self.swap = {"hash": _hash(ticket), "until": now + SWAP_SECONDS, "target": target["id"], "target_name": target["name"],
                     "name": (name or "Browser").strip()[:40], "code": None, "code_until": 0.0, "shows": 0, "guessed": 0}
        self.wrong.pop(who, None)
        # The PIN is used up and leaves the panel, but nobody was paired: the showing ends now and counts as one nobody
        # paired from, so a browser typing the right PIN again and again still meets REST_SECONDS, doubling. Only a
        # completed removal (``replace``) resets that, as a pairing does.
        self.pin, self.showing_until, self.guessed = self._new_pin(), now, 0
        offer = {"name": target["name"], "paired": target["paired"], "seen": target["seen"]}
        return Full(f"This Matrix already has {MAX_DEVICES} paired devices.", offer, ticket)

    def _swap_for(self, ticket, now: float) -> dict:
        """(Under the lock.) The making-room this browser's ``ticket`` is for, or PermissionError."""
        swap = self.swap
        if swap is None or not isinstance(ticket, str) or not ticket or len(ticket) > 100 \
                or not secrets.compare_digest(_hash(ticket).encode(), swap["hash"].encode()):
            raise PermissionError("Start again: type the PIN shown on the panel first.")
        if now >= swap["until"]:
            self.swap = None
            raise PermissionError("That took too long. Start again with a new PIN.")
        return swap

    @property
    def code_showing(self) -> bool:
        """Whether the panel shows a code to remove a device now."""
        swap = self.swap
        return bool(swap and swap["code"] and self.clock() < swap["code_until"])

    def show_code(self, ticket) -> float:
        """Put a fresh code on the panel, with the name of the device it removes, for CODE_SECONDS (asked again while
        it is up: the same code stays). Returns the seconds it shows for, or raises PermissionError."""
        with self._lock:
            now = self.clock()
            swap = self._swap_for(ticket, now)
            if swap["code"] and now < swap["code_until"]:
                return swap["code_until"] - now
            if self.showing:   # (someone else's PIN is up: never swapped from under them)
                raise PermissionError("The panel is showing a PIN for another browser just now. Try again in a minute or two.")
            if swap["shows"] >= CODE_SHOWS:
                self.swap = None
                raise PermissionError(f"That's {CODE_SHOWS} codes shown already. Start again with a new PIN.")
            if swap["until"] - now < CODE_SECONDS:   # (a code never outlives the ticket: its cookie is gone by then)
                self.swap = None
                raise PermissionError("There isn't time left for a new code. Start again with a new PIN.")
            code = self._new_pin()
            while code == self.pin:   # (never the PIN: one can't be typed for the other)
                code = self._new_pin()
            swap.update(code=code, code_until=now + CODE_SECONDS, guessed=0, shows=swap["shows"] + 1)
            return float(CODE_SECONDS)

    def cancel_swap(self, ticket) -> bool:
        """The browser decided not to remove anything: its ticket ends and its code leaves the panel."""
        with self._lock:
            try:
                self._swap_for(ticket, self.clock())
            except PermissionError:
                return False
            self.swap = None
            return True

    def replace(self, code: str, ticket, name: str = "", who: str = "") -> tuple[str, dict | None]:
        """The code from the panel, from the browser holding ``ticket``: the device it names goes and this browser is
        paired, in one write (either both happen or neither). Returns (the new token, the device removed, or None if
        meanwhile there was room without removing anything). Raises PermissionError with a readable reason, having
        changed nothing; a wrong code counts against ``who`` as a wrong PIN does."""
        with self._lock:
            now = self.clock()
            mine = self.wrong.get(who) or [0, 0.0]
            if now < mine[1]:
                raise PermissionError(f"Too many wrong codes. Try again in {int(mine[1] - now) + 1} s.")
            swap = self._swap_for(ticket, now)
            if not swap["code"] or now >= swap["code_until"]:
                raise PermissionError("The code isn't on the panel any more. Show a new one.")
            if not secrets.compare_digest(str(code).replace(" ", "").encode(), swap["code"].encode()):
                if len(self.wrong) > 200:
                    self.wrong = {k: v for k, v in self.wrong.items() if v[1] > now}
                mine[0] += 1
                self.wrong[who] = mine
                swap["guessed"] += 1
                if swap["guessed"] >= CODE_GUESSES:   # enough guesses at this one: it leaves the panel
                    swap["code"], swap["code_until"] = None, 0.0
                if mine[0] >= LOCK_AFTER:
                    mine[0], mine[1] = 0, now + LOCK_SECONDS
                    raise PermissionError(f"Too many wrong codes. Wait {LOCK_SECONDS} s, then show a new one.")
                if swap["code"] is None:
                    raise PermissionError("That code didn't match, and it has been tried too often. Show a new one.")
                raise PermissionError(f"That code didn't match. {LOCK_AFTER - mine[0]} tries left.")
            devices = self._tidy(self.devices())
            target = next((d for d in devices if d["id"] == swap["target"]), None)
            removed = None
            if len(self._phones(devices)) >= MAX_DEVICES:
                if target is None:   # (removed meanwhile, and the place taken again)
                    self.swap = None
                    raise PermissionError(f"{swap['target_name']} has gone already and the Matrix is full again. "
                                          "Start again with a new PIN.")
                devices, removed = [d for d in devices if d is not target], target
                if len(self._phones(devices)) >= MAX_DEVICES:   # (more than the limit paired: one removal isn't room)
                    self.swap = None
                    raise PermissionError("Removing one device isn't enough room here. Remove some in Settings on a paired device.")
            token = secrets.token_urlsafe(32)
            stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            devices.append({"id": secrets.token_hex(4), "name": ((name or "").strip() or swap["name"])[:40],
                            "hash": _hash(token), "paired": stamp, "seen": stamp})
            self._save(devices)   # (one write: the old device gone and the new one in, or, if it fails, neither)
            self.swap = None      # used: never good again
            self.wrong.pop(who, None)
            self.showing_until, self.wasted, self.rest_until = 0.0, 0, 0.0   # (someone paired: as ``pair`` does)
            return token, removed

    def check(self, token: str | None) -> dict | None:
        if not token:
            return None
        if len(token) > 100:
            return None
        digest = _hash(token)
        with self._lock:
            devices = self.devices()
            device = next((d for d in devices if secrets.compare_digest(d["hash"].encode("utf-8", "replace"), digest.encode())), None)
            # (bytes: compare_digest raises on a text hash with non-ASCII characters, which a hand-edited file can hold)
            if device:
                now = dt.datetime.now(dt.timezone.utc)
                if now - dt.datetime.fromisoformat(device["seen"]) > dt.timedelta(minutes=5) and self.clock() >= self._stamp_after:
                    device["seen"] = now.isoformat(timespec="seconds")  # coarse, so the SD card isn't written per request
                    try:
                        self._save(devices)
                    except OSError as error:   # only a note of when it was seen: never a reason to refuse a paired browser
                        self._stamp_after = self.clock() + SEEN_RETRY
                        log.warning("couldn't note when %s was last seen: %s", device.get("name"), error)
            return device

    def remove(self, device_id: str) -> bool:
        """Unpair ``device_id``. A pending removal of that same device (``Full``) ends with it: its code leaves the
        panel and its ticket is no good (there is room now; the new browser pairs with a fresh PIN)."""
        with self._lock:
            devices = self.devices()
            kept = [d for d in devices if d["id"] != device_id]
            if len(kept) == len(devices):
                return False
            self._save(kept)
            if self.swap is not None and self.swap["target"] == device_id:
                self.swap = None
            return True

    # -- other Matrixes in the household (bongo/playdates.py) -------------------------------
    # A Matrix linked to this one is a paired device like a browser (it typed this panel's PIN, or this Matrix made it a
    # token when it typed the other's), marked ``"scope": "matrix"`` with the other's id in ``"peer"``: such a token is
    # only good for the Matrix-to-Matrix playdate calls (the dashboard's guard), never the dashboard itself.
    def add_peer(self, peer: str, name: str) -> str:
        """A token for Matrix ``peer`` to call this one with (its playdate calls only). Replaces an older one for it."""
        with self._lock:
            devices = self._room_for_peer([d for d in self._tidy(self.devices()) if d.get("peer") != peer])
            token = secrets.token_urlsafe(32)
            stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            devices.append({"id": secrets.token_hex(4), "name": (name or "Matrix").strip()[:40], "hash": _hash(token),
                            "paired": stamp, "seen": stamp, "scope": "matrix", "peer": peer})
            self._save(devices)
            return token

    @staticmethod
    def _tidy(devices: list) -> list:
        """Without the Matrixes that paired with the PIN but never finished linking (PENDING_SECONDS)."""
        now = dt.datetime.now(dt.timezone.utc)
        return [d for d in devices if not (d.get("scope") == "matrix" and not d.get("peer") and
                                           now - dt.datetime.fromisoformat(d["paired"]) > dt.timedelta(seconds=PENDING_SECONDS))]

    @staticmethod
    def _room_for_peer(devices: list) -> list:
        """``devices`` with room for one more Matrix: the one longest unheard from goes if it's been STALE_DAYS."""
        peers = sorted((d for d in devices if d.get("scope") == "matrix"), key=lambda d: d["seen"])
        if len(peers) < MAX_PEERS:
            return devices
        oldest = peers[0]
        if dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(oldest["seen"]) > dt.timedelta(days=STALE_DAYS):
            return [d for d in devices if d is not oldest]
        raise PermissionError(f"This Matrix is linked with {MAX_PEERS} others already. Unlink one first.")

    def peer_room(self, peer: str) -> bool:
        """Whether Matrix ``peer`` could be linked here now."""
        with self._lock:
            try:
                self._room_for_peer([d for d in self._tidy(self.devices()) if d.get("peer") != peer])
                return True
            except PermissionError:
                return False

    def peer_hash(self, peer: str) -> str | None:
        """The hash of the token Matrix ``peer`` calls this one with (bongo/playdates.py checks it's that Matrix)."""
        with self._lock:
            return next((d["hash"] for d in self.devices() if d.get("scope") == "matrix" and d.get("peer") == peer), None)

    def restrict(self, device_id: str, peer: str, name: str = "") -> bool:
        """The device ``device_id`` (a Matrix that has just paired with the PIN) becomes Matrix ``peer``'s: playdate
        calls only. Any older device for that Matrix goes."""
        with self._lock:
            devices = self.devices()
            if not any(d["id"] == device_id for d in devices):
                return False
            kept = []
            for d in devices:
                if d["id"] == device_id:
                    d = {**d, "scope": "matrix", "peer": peer, **({"name": name.strip()[:40]} if name.strip() else {})}
                elif d.get("peer") == peer:
                    continue
                kept.append(d)
            self._save(kept)
            return True

    def remove_peer(self, peer: str) -> bool:
        with self._lock:
            devices = self.devices()
            kept = [d for d in devices if d.get("peer") != peer]
            if len(kept) == len(devices):
                return False
            self._save(kept)
            return True

    # -- what the panel shows while pairing ----------------------------------------------
    def overlay(self, fonts):
        """A Live.overlay: while a PIN is requested, the panel shows PAIR and the PIN; while a code to remove a device
        is (it comes first: only ever one of them is up, see ``show_code``), REMOVE?, the device's name and the code."""
        def draw(frame: Image.Image) -> Image.Image:
            swap = self.swap
            if swap and swap["code"] and self.clock() < swap["code_until"]:
                return code_screen(frame.size, fonts, swap["target_name"], swap["code"])
            if not self.showing:
                return frame
            w, h = frame.size
            img = Image.new("RGB", (w, h), (7, 9, 12))
            small, big = fonts("5x7"), fonts("7x13B" if w >= 52 else "6x10")
            pin = f"{self.pin[:3]} {self.pin[3:]}" if big.width(self.pin + " ") <= w - 2 else self.pin
            top = max(0, (h - 22) // 2)
            small.draw(img, (w - small.width("PAIR")) // 2, top + 7, "PAIR", (143, 180, 255))
            big.draw(img, (w - big.width(pin)) // 2, top + 21, pin, (255, 227, 179))
            return img
        return draw


# -- the screen that confirms removing a device ------------------------------------------------------------------------
CODE_BACK = (7, 9, 12)
CODE_ASK = (255, 140, 120)     # REMOVE?: warm, so it isn't taken for the PAIR screen
CODE_NAME = (235, 235, 235)
CODE_LABEL = (143, 180, 255)
CODE_DIGITS = (255, 227, 179)
CODE_FONTS = (("5x7", "7x13B"), ("4x6", "6x10"), ("4x6", "5x7"))   # the biggest that fits the panel (or its safe area)


def _fit(font, text: str, room: int) -> str:
    """``text`` cut to ``room`` pixels of ``font``, with ".." where it was cut."""
    if font.width(text) <= room:
        return text
    while text and font.width(text + "..") > room:
        text = text[:-1]
    return text.rstrip() + ".."


def code_layout(size, fonts, name: str, code: str) -> list:
    """Where each line of the code screen goes on a ``size`` panel: [(font, x, baseline, text, colour)]. What it says
    is what it's for: REMOVE (and DEVICE, CODE TO CONFIRM where there is room), the device's name, the code."""
    w, h = size
    for small_name, big_name in CODE_FONTS:
        small, big = fonts(small_name), fonts(big_name)
        digits = f"{code[:3]} {code[3:]}" if big.width(code + " ") <= w - 2 else code
        pitch = small.cap + small.descent + 1
        tall = h >= 3 * pitch + 1 + big.cap + 8    # room for a CODE line too (a 64x64 panel)
        block = (3 if tall else 2) * pitch + 1 + big.cap
        if big.width(digits) > w or block > h:
            continue
        ask = next((t for t in ("REMOVE DEVICE?", "REMOVE?") if small.width(t) <= w - 2), "REMOVE?")
        lines, y = [], (h - block) // 2
        for font, text, colour in ((small, ask, CODE_ASK), (small, _fit(small, name or "Browser", w - 2), CODE_NAME),
                                   *([(small, next((t for t in ("CODE TO CONFIRM", "CODE") if small.width(t) <= w - 2), "CODE"),
                                       CODE_LABEL)] if tall else [])):
            lines.append((font, (w - font.width(text)) // 2, y + font.cap, text, colour))
            y += pitch
        lines.append((big, (w - big.width(digits)) // 2, y + 1 + big.cap, digits, CODE_DIGITS))
        return lines
    return [(fonts("4x6"), 0, min(h, 5), code, CODE_DIGITS)]   # (a tiny safe area: the code at least)


def code_screen(size, fonts, name: str, code: str) -> Image.Image:
    img = Image.new("RGB", size, CODE_BACK)
    for font, x, baseline, text, colour in code_layout(size, fonts, name, code):
        font.draw(img, x, baseline, text, colour)
    return img
