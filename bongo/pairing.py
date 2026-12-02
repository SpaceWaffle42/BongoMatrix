"""PIN pairing for the dashboard, as in v2: the panel shows a PIN, the browser types it in.

Paired browsers get a long random token in a cookie; only its SHA-256 is stored. Five wrong PINs
from one address stop that address trying for a minute (nobody else: a stranger on the network can't
lock the owner out). After GUESSES wrong PINs in all, from anywhere, a new PIN is drawn and the panel
shows it. A new PIN is drawn after every successful pairing.

Asking for the PIN needs no pairing (how else would a first browser get in?), so anything on the
network can ask. It can't keep the panel covered that way: one showing lasts PIN_MOST at the most
however often it's asked for, and each showing that ends with nobody pairing makes strangers wait
longer before the next (REST_SECONDS, doubling up to REST_MOST). A paired browser never waits.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import secrets
import tempfile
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

    @staticmethod
    def _new_pin() -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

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
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(devices, f, indent=2)
            os.chmod(tmp, 0o600)
            durable.replace(tmp, self.path)
        except BaseException:   # (a full card: the half-written temporary file must not stay and fill it further)
            Path(tmp).unlink(missing_ok=True)
            raise

    # -- the flow ------------------------------------------------------------------------
    def show_pin(self, paired: bool = True) -> float:
        """Put a PIN on the panel for PIN_SECONDS. A fresh PIN each time it appears; pressing
        again while it's up just keeps it there (to PIN_MOST in all), so nobody can swap it under
        someone typing. Returns 0, or the seconds a browser that isn't ``paired`` must wait first:
        the panel isn't anyone's to cover for as long as they like."""
        with self._lock:
            now = self.clock()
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
            elif sum(1 for d in devices if d.get("scope") != "matrix") >= MAX_DEVICES:
                raise PermissionError(f"This display already has {MAX_DEVICES} paired devices. Remove one first.")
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
        with self._lock:
            devices = self.devices()
            kept = [d for d in devices if d["id"] != device_id]
            if len(kept) == len(devices):
                return False
            self._save(kept)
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
        """A Live.overlay: while a PIN is requested, the panel shows PAIR and the PIN."""
        def draw(frame: Image.Image) -> Image.Image:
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
