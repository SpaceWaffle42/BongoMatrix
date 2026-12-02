"""Playdates: the pet of another Matrix in the household comes over to play (council 24 Nov; the Pet page's Playdates card).

Who: only the Matrixes of this household, found on this network as the hub finds them (bongo/hub.py: mDNS, same
network) and **linked** once with the pairing everyone already knows (bongo/pairing.py): this Matrix asks the other to
show its PIN, the owner types it here, and the two swap tokens. A Matrix's token on another is a paired device marked
``"scope": "matrix"``, good for the calls below and nothing else (the dashboard's guard). Nothing goes over the internet:
a Matrix is only ever asked at the address mDNS gave on this network, and never follows a redirect.

How a visit goes (the **host** draws everything; the **visitor** only says what its pet is):

    host owner: Invite  ->  POST visitor /api/playdates/peer/invite {host}
       visitor auto-accepts:  {accepted, pet}           (pet: kind, name, coat, outfit only)
       or asks on its Pet page:  {asked}  ...  Yes ->  POST host /api/playdates/peer/answer {yes, pet}
    visitor, every BEAT s  ->  POST host /api/playdates/peer/beat   ->  {state: visiting | queued | ended, ...}
    either owner ends it    ->  POST the other /api/playdates/peer/end {reason}

Up to MAX_GUESTS visitors (3 pets on screen with the host's); more wait in a queue and come in as a place frees. A visit
ends when an owner sends the pet home (or brings it home), at the host's time limit (default 30 min; the visitor waves
in the last minute), at bedtime on either side (the Matrix's sleep hours, or the pet's lights out), or when the two
lose touch: the host lets a visitor go after LOST s without a beat; a visitor goes home after LOST s without an answer
(so about 20 s after the host goes off). Nothing about a visit is written to the SD card: a restart on either side
simply ends it (the other side finds out on the next beat, or by the silence). The links are kept (data/playdate-links.json).

Every interval (beats, losing touch, the time limit, invites and the queue) runs on the monotonic clock (``mono``), so
the clock being set (a Pi has no clock of its own: NTP steps it) never ends a visit or keeps one going; the wall clock
(``clock``) is only asked the time of day (bedtime).

Each call to another Matrix has one deadline for the whole call (``http_call``), and the linked Matrixes are asked
side by side (``_each``), so a slow or silent one never holds up the rest. Before this Matrix sends a link's token to
an address it checks that the Matrix there is the one it linked with (``_verify``: it must answer a fresh challenge
with the token this Matrix gave it, which only that Matrix has). A link's own token (the one this Matrix calls the
other with) is kept as it is, like a browser's cookie: it has to be sent, so it can't be kept as a hash; the token the
other Matrix calls this one with is a paired device, kept as a hash like every other (bongo/pairing.py). The file is
readable by the Matrix's own user only and is never in a backup.

Accepted risks (a home network, v1; the final review of 30 Nov):

- **A device relaying on the network.** Something on the LAN that announces itself (mDNS) as a linked Matrix and passes
  the challenge on to the real one gets through ``_verify`` and is sent the link's token. That token is only good for
  the playdate calls (hello, invite, beat, end, unlink), never the dashboard.
- **The address linking goes to isn't checked.** ``link_finish`` sends the PIN to the address mDNS gave for that
  Matrix before anything can be checked, as a browser typing the PIN into matrix.local does today. A device relaying
  at that very moment could pair as a browser.
- A single "doesn't know you" answer could come from anything on the network, so a link only needs the PIN again when
  the Matrix keeps saying so for DENIED_SURE s.

While its pet is out, a visitor's Pet screens show the home empty with a sign on the wall; when it comes back it waves
at the door (bongo/modules/pet/playdate.py draws both, and the host's playdate). ``current()`` is the one Service the
player's Pet screens read.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from bongo import durable, pets

log = logging.getLogger("bongo.playdates")

MAX_GUESTS = 2          # visitors on screen at once (3 pets with the host's)
QUEUE_MOST = 4          # visitors waiting for a place
BEAT = 5.0              # s between a visitor's beats
LOST = 15.0             # s without contact before a visit ends (each side)
WAVE = 60.0             # s before the time limit that the visitor starts waving goodbye
ASK = 120.0             # s an invite waits for an answer
ENDED_KEPT = 120.0      # s the host remembers why a visit ended, to tell the visitor on its next beat
HELLO_EVERY = 30.0      # s between asking each linked Matrix what its pet is
REPLY_BYTES = 64 * 1024
COOKIE = "bongo_device"
PEER_ID = re.compile(r"[A-Za-z0-9_-]{1,24}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,100}")    # what bongo/pairing.py makes (secrets.token_urlsafe): nothing else is kept or sent
HEADER_BYTES = 16 * 1024
LEAVING_MOST = 120.0    # s a visitor going home is kept for the host's screen to draw it walking out, at most: the
#                         screen says when it's through the door (``walked_out``); this is only in case none does.
#                         Safely past the longest walk-out: the pet module looks for a clear way out for up to 25 s
#                         (playdate.LEAVE_MOST), each time up to 40 s ahead (playdate.EXIT_AHEAD), and the walk
#                         itself takes seconds
DENIED_SURE = 60.0      # s a Matrix must keep saying it doesn't know this one before the link needs the PIN again
DENIED_FORGOTTEN = 600.0  # ...counted afresh after this long
NIGHT = (22, 7)         # the pet's lights out (bongo/modules/pet/roam.py NIGHT): no playdates then


class PlaydateError(Exception):
    """Something the owner is told in words (``status``: the HTTP status the dashboard answers with)."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


# -- what crosses the network, checked ---------------------------------------------------------------------------
def clean_name(value, most: int = 40) -> str:
    """A Matrix's name as another one says it: printable, short."""
    text = "".join(c for c in str(value if isinstance(value, str) else "") if c.isprintable())
    return text.strip()[:most]


def clean_peer(value) -> str | None:
    return value if isinstance(value, str) and PEER_ID.fullmatch(value) else None


def clean_token(value) -> str | None:
    """``value`` if it looks like a device token, else None. A token is sent in a Cookie header, so it must never hold
    a space, a line break or anything else that could add to that header (a token from another Matrix isn't trusted)."""
    return value if isinstance(value, str) and TOKEN.fullmatch(value) else None


def clean_pet(raw) -> dict | None:
    """A visiting pet as another Matrix describes it: kind, name, coat and outfit only, each checked against the art
    this Matrix has (an unknown coat is the kind's own, an outfit it hasn't art for is left off). None: not a pet."""
    if not isinstance(raw, dict) or raw.get("kind") not in pets.kinds():
        return None
    kind = raw["kind"]
    name = raw.get("name")
    name = name.strip() if isinstance(name, str) and pets.NAME.fullmatch(name.strip()) else pets.default_name(kind)
    coat = raw.get("coat") if isinstance(raw.get("coat"), str) and raw.get("coat") in pets.coats(kind) else ""
    have = set(pets.collars(kind))
    outfit = []
    for piece in raw.get("outfit") if isinstance(raw.get("outfit"), list) else []:
        if not isinstance(piece, str) or piece in outfit or len(outfit) >= 3:
            continue
        if (piece.startswith("collar_") and piece[7:] in have) or piece in OUTFITS:
            outfit.append(piece)
    return {"kind": kind, "name": name, "coat": coat, "outfit": outfit}


OUTFITS = {"santa_hat", "antlers", "red_bow", "heart_glasses", "cupid"}   # pets.wearing's seasonal pieces


def pet_of(config: dict, now: dt.datetime) -> dict:
    """This Matrix's pet as it goes visiting: what it is and what it has on today (never its decor or anything else)."""
    pet = pets.of(config)
    return {"kind": pet.kind, "name": pet.name, "coat": pet.coat, "outfit": list(pets.wearing(pet, now.date()))}


def zone(config: dict):
    try:
        return ZoneInfo(config["timezone"]) if config.get("timezone") else None
    except (KeyError, ValueError):
        return None


def bedtime(config: dict, now: dt.datetime) -> bool:
    """House bedtime: the Matrix's sleep hours (Settings > Sleep), or the pet's lights out."""
    if now.hour >= NIGHT[0] or now.hour < NIGHT[1]:
        return True
    sleep = config.get("sleep") if isinstance(config.get("sleep"), dict) else {}
    if sleep.get("enabled", True) is not False and sleep.get("from") and sleep.get("to"):
        from bongo.schedule import within
        try:
            return within(now, sleep["from"], sleep["to"])
        except (TypeError, ValueError):
            return False
    return False


# -- talking to another Matrix (its dashboard, on this network) --------------------------------------------------------
def http_call(address: str, port: int, method: str, path: str, body=None, token: str | None = None,
              timeout: float = 3.0) -> tuple[int, dict, dict]:
    """(status, JSON answer or {}, headers) from another Matrix, within ``timeout`` s for the whole call (connecting,
    sending and reading together: a Matrix that answers a byte at a time is cut off all the same). Never follows a
    redirect, never reads more than REPLY_BYTES; raises OSError when it can't be reached or doesn't answer in time."""
    deadline = time.monotonic() + timeout

    def left() -> float:
        rest = deadline - time.monotonic()
        if rest <= 0:
            raise OSError("timed out")
        return rest
    data = json.dumps(body).encode() if body is not None else b""
    head = [f"{method} {path} HTTP/1.1", f"Host: {address}:{int(port)}", "Accept: application/json", "Connection: close",
            f"Content-Length: {len(data)}"]
    if body is not None:
        head.append("Content-Type: application/json")
    if token:
        if not clean_token(token):
            raise OSError("not a device token")
        head.append(f"Cookie: {COOKIE}={token}")
    request = ("\r\n".join(head) + "\r\n\r\n").encode() + data
    with socket.create_connection((address, int(port)), timeout=left()) as sock:
        sock.settimeout(left())
        sock.sendall(request)
        got = bytearray()
        while len(got) < REPLY_BYTES + HEADER_BYTES:
            sock.settimeout(left())
            chunk = sock.recv(65536)
            if not chunk:
                break
            got += chunk
            end = got.find(b"\r\n\r\n")
            if end >= 0:
                length = re.search(rb"(?im)^content-length:\s*(\d+)\s*$", bytes(got[:end]))
                if length and len(got) - end - 4 >= int(length[1]):
                    break
    try:
        reply = http.client.HTTPResponse(_Replayed(bytes(got)))
        reply.begin()
        raw = reply.read(REPLY_BYTES + 1)
    except (http.client.HTTPException, ValueError) as error:
        raise OSError(str(error) or "a broken answer") from error
    try:
        answer = json.loads(raw[:REPLY_BYTES].decode()) if raw else {}
    except ValueError:
        answer = {}
    return reply.status, answer if isinstance(answer, dict) else {}, {k.lower(): v for k, v in reply.getheaders()}


class _Replayed:
    """An answer already read off the network, for http.client to make sense of."""

    def __init__(self, data: bytes):
        self.data = data

    def makefile(self, *_args, **_kw):
        return io.BytesIO(self.data)


def token_from(headers: dict) -> str | None:
    cookie = headers.get("set-cookie") or ""
    match = re.search(rf"{COOKIE}=([^;]+)", cookie)
    return clean_token(match[1]) if match else None


# -- the state ----------------------------------------------------------------------------------------------------
@dataclass
class Guest:
    peer: str
    matrix: str              # its Matrix's name
    pet: dict
    since: float
    heard: float


@dataclass
class Away:
    host: str
    matrix: str              # the host Matrix's name
    state: str               # joining (said yes), queued (waiting for a place there), visiting (gone: its home is empty)
    since: float
    heard: float
    beat_at: float = 0.0


@dataclass
class Service:
    me: str                                  # this Matrix's id (as the hub announces it)
    load: object                             # () -> the config
    pairing: object                          # bongo.pairing.Pairing
    directory: object = None                 # () -> [{"id", "name", "address", "port"}]: the household on this network
    call: object = http_call                 # how another Matrix is asked (tests: another app's test client)
    links_path: Path | None = None
    clock: object = time.time                        # the wall clock: only for the time of day (bedtime)
    mono: object = time.monotonic                    # every interval
    guests: dict = field(default_factory=dict)       # peer -> Guest (host: on screen, in the order they came)
    queue: list = field(default_factory=list)        # Guests waiting for a place
    asking: dict = field(default_factory=dict)       # peer -> when this Matrix invited it (waiting for its answer)
    ended: dict = field(default_factory=dict)        # peer -> (why, when): told on its next beat
    leaving: list = field(default_factory=list)      # (peer, pet, when): the host draws them walking out
    away: Away | None = None                         # visitor: its pet is at another Matrix
    invites: dict = field(default_factory=dict)      # host peer -> {"matrix", "when"}: waiting for this owner's answer
    home_at: tuple | None = None                     # (when, host's Matrix name): it came home (it waves at the door)
    hello: dict = field(default_factory=dict)        # peer -> {"pet", "allow", "away", "at"}
    links: dict = field(default_factory=dict)        # peer -> {"name", "token"}; "broken": its token stopped working;
    #                                                  "gone" (with "hash"): unlinked here, the other still to be told
    verified: dict = field(default_factory=dict)     # peer -> (address, port) it proved itself at
    denied: dict = field(default_factory=dict)       # peer -> when a Matrix there first said it doesn't know this one
    _limit: tuple | None = field(default=None, repr=False)   # (when read, the time limit): read once a second at most
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _file_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self):
        self.links = self._read_links()

    # -- the household and the links ----------------------------------------------------------------------------
    def _read_links(self) -> dict:
        if self.links_path is None:
            return {}
        try:
            raw = json.loads(Path(self.links_path).read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        out = {}
        for p, v in raw.items():
            if not (clean_peer(p) and isinstance(v, dict) and clean_token(v.get("token"))):
                continue
            out[p] = {"name": clean_name(v.get("name")), "token": v["token"]}
            if v.get("broken") is True:
                out[p]["broken"] = True
            if v.get("gone") is True and isinstance(v.get("hash"), str) and re.fullmatch(r"[0-9a-f]{64}", v["hash"]):
                out[p].update(gone=True, hash=v["hash"])
        return out

    def _save_links(self) -> None:
        """Written outside the lock (the card is slow; the Pet screens wait on the lock): a copy taken under it."""
        if self.links_path is None:
            return
        with self._lock:
            links = json.loads(json.dumps(self.links))
        with self._file_lock:
            path = Path(self.links_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(links, f, indent=2)
                os.chmod(tmp, 0o600)
                durable.replace(tmp, path)
            except BaseException:   # (a full card: the half-written temporary file must not stay and fill it further)
                Path(tmp).unlink(missing_ok=True)
                raise

    def linked(self, peer: str) -> dict | None:
        """The link with Matrix ``peer`` if there is one in use (not one being forgotten)."""
        link = self.links.get(peer)
        return None if link is None or link.get("gone") else link

    def household(self) -> list[dict]:
        """The other Matrixes on this network (mDNS), as {"id", "name", "address", "port"}."""
        try:
            found = list(self.directory()) if self.directory else []
        except Exception:   # noqa: BLE001 - no hub, no household; never an error page
            found = []
        return [p for p in found if isinstance(p, dict) and clean_peer(p.get("id")) and p["id"] != self.me]

    def _where(self, peer: str) -> dict:
        found = next((p for p in self.household() if p["id"] == peer), None)
        if found is None:
            raise PlaydateError("That Matrix isn't on this network just now.")
        return found

    def _ask(self, peer: str, method: str, path: str, body=None, token: str | None = None, timeout: float = 3.0):
        """(status, answer, headers) from Matrix ``peer``, with its link's token unless one is given (then only once
        the Matrix at that address has shown it is the one linked: ``_verify``). The whole call, the check included,
        has ``timeout`` s."""
        where = self._where(peer)
        deadline = time.monotonic() + timeout
        mine = token is None
        if mine:
            with self._lock:
                link = self.links.get(peer)
                if link is None:
                    raise PlaydateError("Link this Matrix first.")
                token, known = link["token"], link.get("hash")
            self._verify(peer, where, known, timeout)
        rest = max(0.2, deadline - time.monotonic())
        status, answer, headers = self.call(where["address"], where["port"], method, path, body, token, rest)
        if status in (401, 403) and mine and path.startswith("/api/playdates/peer/"):
            with self._lock:   # (it doesn't know this Matrix any more: the link needs the PIN again)
                link = self.links.get(peer)
                if link is not None and not link.get("gone") and link.get("token") == token:
                    link["broken"] = True
            self.pairing.remove_peer(peer)
            self._save_links()
        return status, answer, headers

    def _verify(self, peer: str, where: dict, known: str | None = None, timeout: float = 3.0) -> None:
        """Make sure the Matrix at ``where`` is Matrix ``peer`` before its link's token goes there: it answers a
        fresh challenge keyed with the token this Matrix gave it (whose hash is all this one keeps: the paired device,
        or ``known``). Raises OSError (as if it can't be reached) when it can't."""
        at = (where["address"], where["port"])
        if self.verified.get(peer) == at:
            return
        key = known or self.pairing.peer_hash(peer)
        if key is None:
            raise OSError("not linked here any more")
        nonce = secrets.token_urlsafe(16)
        status, answer, _ = self.call(where["address"], where["port"], "POST", "/api/playdates/prove",
                                      {"id": self.me, "nonce": nonce}, None, timeout)
        want = proof(key, nonce, self.me, peer)
        if status == 404 and not known:
            # the Matrix there doesn't know this one: if it's that Matrix, it was unlinked there. One answer could be
            # anything on the network saying so: the link needs the PIN again only when it still says so a minute on
            now = self.mono()
            with self._lock:
                first = self.denied.setdefault(peer, now)
                if now - first > DENIED_FORGOTTEN:
                    first = self.denied[peer] = now
                link = self.links.get(peer)
                sure = now - first >= DENIED_SURE
                if sure and link is not None and not link.get("gone"):
                    link["broken"] = True
            if sure:
                self._save_links()
        if status != 200 or not isinstance(answer.get("proof"), str) or not hmac.compare_digest(answer["proof"].encode("utf-8", "replace"), want.encode()):
            raise OSError("that isn't the Matrix linked with")
        self.verified[peer] = at
        self.denied.pop(peer, None)

    def prove(self, data: dict) -> dict:
        """The other end of ``_verify``: Matrix ``data["id"]`` asks this one to show it holds the token it was given."""
        asker, nonce = clean_peer(data.get("id")), data.get("nonce")
        if asker is None or not isinstance(nonce, str) or not 8 <= len(nonce) <= 64:
            raise PlaydateError("That isn't a challenge.", 422)
        with self._lock:
            link = self.links.get(asker)
            token = link["token"] if link is not None else None
        if token is None:
            raise PlaydateError("Not linked with that Matrix.", 404)
        return {"proof": proof(hashlib.sha256(token.encode()).hexdigest(), nonce, asker, self.me)}

    def _each(self, jobs: list, timeout: float) -> None:
        """Run ``jobs`` (callables, each asking one Matrix) side by side, waiting at most ``timeout`` s in all: a slow
        one is left to finish (or time out) on its own."""
        threads = [threading.Thread(target=self._quiet, args=(job,), daemon=True, name="playdates-ask") for job in jobs]
        for th in threads:
            th.start()
        end = time.monotonic() + timeout
        for th in threads:
            th.join(max(0.0, end - time.monotonic()))

    @staticmethod
    def _quiet(job) -> None:
        try:
            job()
        except (OSError, PlaydateError):
            pass
        except Exception:   # noqa: BLE001 - one Matrix's odd answer never stops the rest
            log.exception("asking another Matrix failed")

    def _name(self) -> str:
        from bongo import netname
        return clean_name(self.load().get("name")) or netname.DEFAULT_NAME

    def link_start(self, peer: str) -> None:
        """Ask Matrix ``peer`` to show its PIN (as a browser pairing with it would)."""
        try:
            status, answer, _ = self._ask(peer, "POST", "/api/pair/show", {}, token="")
        except OSError as error:
            raise PlaydateError(f"Couldn't reach that Matrix ({error}).", 502) from error
        if status != 200:
            raise PlaydateError(answer.get("error") or f"That Matrix said no ({status}).", 409)

    def link_finish(self, peer: str, pin: str) -> None:
        """Pair with Matrix ``peer`` using the PIN on its panel (as a Matrix: its token there is good for the playdate
        calls only, and has its own places, never a phone's), and give it a token to call this one with. If anything
        fails part way, neither side keeps a device for the other."""
        where = self._where(peer)
        if not self.pairing.peer_room(peer):
            raise PlaydateError(f"This Matrix is linked with {self.pairing.MAX_PEERS} others already. Unlink one first.")
        try:
            status, answer, headers = self.call(where["address"], where["port"], "POST", "/api/pair",
                                                {"pin": str(pin)[:12], "name": f"Matrix: {self._name()}"[:40], "matrix": True},
                                                None, 3.0)
        except OSError as error:
            raise PlaydateError(f"Couldn't reach that Matrix ({error}).", 502) from error
        theirs = token_from(headers) if status == 200 else None
        if not theirs:
            raise PlaydateError(answer.get("error") or "That PIN didn't work.", 403 if status == 403 else 409)
        try:
            mine = self.pairing.add_peer(peer, f"Matrix: {clean_name(where.get('name')) or peer}")
        except PermissionError as error:
            self._forget_there(where, theirs)
            raise PlaydateError(str(error)) from error
        try:
            status, answer, _ = self.call(where["address"], where["port"], "POST", "/api/playdates/peer/join",
                                          {"id": self.me, "name": self._name(), "token": mine}, theirs, 3.0)
        except OSError as error:
            status, answer = 0, {"error": f"Couldn't reach that Matrix ({error})."}
        if status != 200:
            self.pairing.remove_peer(peer)
            self._forget_there(where, theirs)
            raise PlaydateError(answer.get("error") or "That Matrix couldn't finish linking.", 409)
        with self._lock:
            self.links[peer] = {"name": clean_name(where.get("name")), "token": theirs}
            self.hello.pop(peer, None)   # (asked what its pet is on the next tick)
            self.verified[peer] = (where["address"], where["port"])
        self._save_links()
        log.info("linked with the Matrix %s for playdates", clean_name(where.get("name")) or peer)

    def _forget_there(self, where: dict, token: str) -> None:
        """A link that failed part way: the other Matrix drops the device it made for this one (best effort; it
        drops one that never finished linking by itself after a while: bongo/pairing.py)."""
        try:
            self.call(where["address"], where["port"], "POST", "/api/playdates/peer/unlink", {}, token, 2.0)
        except OSError:
            pass

    def joined(self, peer: str, name: str, token: str) -> None:
        """The other end of link_finish: Matrix ``peer`` paired here and sent the token to call it with."""
        if not clean_peer(peer) or peer == self.me or not clean_token(token):
            raise PlaydateError("That isn't a Matrix's link.", 422)
        with self._lock:
            self.links[peer] = {"name": clean_name(name), "token": token}
            self.hello.pop(peer, None)
            self.verified.pop(peer, None)
        self._save_links()

    def unlink(self, peer: str, tell: bool = True) -> None:
        """Forget the link with Matrix ``peer``. ``tell``: tell it too; if it can't be reached now, it is told the
        next time it's on the network (the token and the hash to check it by are kept just for that)."""
        told = not tell
        with self._lock:
            link = self.links.get(peer)
        if tell and link is not None and not link.get("gone"):
            try:
                status, _, _ = self._ask(peer, "POST", "/api/playdates/peer/unlink", {}, timeout=2.0)
                told = status in (200, 401, 403)
            except (OSError, PlaydateError):
                told = False
        known = self.pairing.peer_hash(peer)
        with self._lock:
            if told or link is None or link.get("gone") or not known:
                self.links.pop(peer, None)
            else:
                self.links[peer] = {"name": link.get("name", ""), "token": link["token"], "gone": True, "hash": known}
            self.hello.pop(peer, None)
            self.verified.pop(peer, None)
            self._drop(peer, "unlinked")
            if self.away and self.away.host == peer:
                self._go_home("unlinked")
            self.invites.pop(peer, None)
        self._save_links()
        self.pairing.remove_peer(peer)

    def _tell_unlinked(self, peer: str) -> None:
        """A link forgotten here while the other Matrix was off: tell it now it's back."""
        try:
            status, _, _ = self._ask(peer, "POST", "/api/playdates/peer/unlink", {}, timeout=2.0)
        except (OSError, PlaydateError):
            return
        if status in (200, 401, 403, 404):
            with self._lock:
                if self.links.get(peer, {}).get("gone"):
                    self.links.pop(peer, None)
            self._save_links()

    # -- settings and the clock ------------------------------------------------------------------------------------
    def settings(self) -> dict:
        return pets.playdate_settings(self.load())

    def _now(self, config=None) -> dt.datetime:
        config = config or self.load()
        return dt.datetime.fromtimestamp(self.clock(), zone(config))

    def bedtime(self) -> bool:
        config = self.load()
        return bedtime(config, self._now(config))

    def my_pet(self) -> dict:
        config = self.load()
        return pet_of(config, self._now(config))

    def limit(self) -> float | None:
        """The time limit in s (None: until sent home). Read from the config once a second at most: the Pet screens
        ask it every frame (view)."""
        now = self.mono()
        if self._limit is None or not 0 <= now - self._limit[0] < 1.0:
            minutes = self.settings()["minutes"]
            self._limit = (now, minutes * 60.0 if minutes else None)
        return self._limit[1]

    # -- the host's side -----------------------------------------------------------------------------------------
    def invite(self, peer: str) -> dict:
        """The owner invites Matrix ``peer``'s pet over."""
        with self._lock:
            if not self.settings()["allow"]:
                raise PlaydateError("Visitors are switched off here.")
            if self.bedtime():
                raise PlaydateError("It's bedtime here: no playdates until morning.")
            if self.away is not None:   # (out, on its way, or waiting for a place elsewhere: never host as well)
                raise PlaydateError("Your pet is out at a playdate itself.")
            if peer in self.guests or any(g.peer == peer for g in self.queue):
                raise PlaydateError("That pet is already here.")
            if peer in self.links and self.links[peer].get("broken"):
                raise PlaydateError("That Matrix needs linking again.")
            if len(self.queue) >= QUEUE_MOST:
                raise PlaydateError("Too many pets are waiting already.")
        try:
            status, answer, _ = self._ask(peer, "POST", "/api/playdates/peer/invite", {"matrix": self._name()})
        except OSError as error:
            raise PlaydateError(f"Couldn't reach that Matrix ({error}).", 502) from error
        if status != 200:
            raise PlaydateError(answer.get("error") or f"That Matrix said no ({status}).")
        if answer.get("accepted"):
            pet = clean_pet(answer.get("pet"))
            if pet is None:
                raise PlaydateError("That Matrix's pet isn't one this Matrix can draw.", 422)
            return {"state": self._admit(peer, pet)}
        if answer.get("asked"):
            with self._lock:
                self.asking[peer] = self.mono()
            return {"state": "asked"}
        raise PlaydateError("That Matrix gave an answer this one doesn't understand.", 502)

    def _admit(self, peer: str, pet: dict) -> str:
        with self._lock:
            now = self.mono()
            self.asking.pop(peer, None)
            self.ended.pop(peer, None)
            if peer in self.guests:
                return "visiting"
            if self.away is not None:
                raise PlaydateError("This Matrix's pet is out at a playdate itself.")
            matrix = self.links.get(peer, {}).get("name") or peer
            guest = Guest(peer, matrix, pet, now, now)
            if len(self.guests) < MAX_GUESTS:
                self.guests[peer] = guest
                log.info("playdate: %s came over from %s", pet["name"], matrix)
                return "visiting"
            self.queue = [g for g in self.queue if g.peer != peer]
            if len(self.queue) >= QUEUE_MOST:
                raise PlaydateError("Too many pets are waiting already.")
            self.queue.append(guest)
            return "queued"

    def _drop(self, peer: str, why: str) -> bool:
        """A visitor goes (or stops waiting); its Matrix is told on its next beat. Under the lock."""
        now = self.mono()
        guest = self.guests.pop(peer, None)
        waiting = next((g for g in self.queue if g.peer == peer), None)
        self.queue = [g for g in self.queue if g.peer != peer]
        self.asking.pop(peer, None)
        if guest is None and waiting is None:
            return False
        self.ended[peer] = (why, now)
        if guest is not None:
            self.leaving.append((peer, guest.pet, now))
            log.info("playdate: %s went home (%s)", guest.pet["name"], why)
        self._promote()
        return True

    def _promote(self) -> None:
        now = self.mono()
        while self.queue and len(self.guests) < MAX_GUESTS:
            g = self.queue.pop(0)
            g.since = now
            self.guests[g.peer] = g

    def send_home(self, peer: str) -> None:
        """The host's owner sends a visitor (or one waiting) home."""
        with self._lock:
            if not self._drop(peer, "sent home"):
                raise PlaydateError("That pet isn't here.", 404)
        try:
            self._ask(peer, "POST", "/api/playdates/peer/end", {"reason": "sent home"}, timeout=2.0)
        except (OSError, PlaydateError):
            pass   # it hears on its next beat anyway

    def ends_at(self, guest: Guest) -> float | None:
        limit = self.limit()
        return guest.since + limit if limit else None

    # what the visitor's Matrix asks
    def peer_answer(self, peer: str, data: dict) -> dict:
        with self._lock:
            if peer not in self.asking:
                raise PlaydateError("That invite has run out.")
            if data.get("yes") is not True:
                self.asking.pop(peer, None)
                return {"state": "declined"}
            if not self.settings()["allow"] or self.bedtime() or self.away is not None:
                self.asking.pop(peer, None)
                raise PlaydateError("The playdate is off: try again later.")
        pet = clean_pet(data.get("pet"))
        if pet is None:
            raise PlaydateError("That isn't a pet this Matrix can draw.", 422)
        return {"state": self._admit(peer, pet)}

    def peer_beat(self, peer: str) -> dict:
        with self._lock:
            now = self.mono()
            if peer in self.guests:
                g = self.guests[peer]
                g.heard = now
                end = self.ends_at(g)
                return {"state": "visiting", "matrix": self._name(),
                        "left": None if end is None else max(0, round(end - now)),
                        "wave": end is not None and end - now <= WAVE}
            for k, g in enumerate(self.queue):
                if g.peer == peer:
                    g.heard = now
                    return {"state": "queued", "place": k + 1, "matrix": self._name()}
            why = self.ended.get(peer, ("it isn't expected there", 0))[0]
            return {"state": "ended", "reason": why}

    def peer_end(self, peer: str, data: dict) -> dict:
        """The other Matrix ends the visit, whichever side of it this one is."""
        why = data.get("reason") if data.get("reason") in REASONS else "ended"
        with self._lock:
            dropped = self._drop(peer, why)
            if self.away is not None and self.away.host == peer:
                self._go_home(why)
                dropped = True
            self.invites.pop(peer, None)
        return {"ok": dropped}

    # -- the visitor's side ----------------------------------------------------------------------------------------
    def peer_invite(self, peer: str, data: dict) -> dict:
        """Matrix ``peer`` invites this Matrix's pet over."""
        with self._lock:
            if self.bedtime():
                raise PlaydateError("It's bedtime at that Matrix.")
            if self.away is not None:
                raise PlaydateError("That pet is already out at a playdate.")
            if self.guests or self.queue or self.asking:
                raise PlaydateError("That pet has visitors of its own just now.")
            matrix = clean_name(data.get("matrix")) or self.links.get(peer, {}).get("name") or peer
            if self.settings()["auto_accept"]:
                now = self.mono()
                self.invites.clear()
                self.away = Away(peer, matrix, "joining", now, now)
                return {"accepted": True, "pet": self.my_pet()}
            if len(self.invites) >= 4 and peer not in self.invites:
                raise PlaydateError("That Matrix has invites waiting already.")
            self.invites[peer] = {"matrix": matrix, "when": self.mono()}
            return {"asked": True}

    def answer(self, peer: str, yes: bool) -> dict:
        """This owner answers an invite on the Pet page."""
        with self._lock:
            invite = self.invites.pop(peer, None)
            if invite is None:
                raise PlaydateError("That invite has run out.", 404)
            if yes and self.away is not None:
                raise PlaydateError("Your pet is already out at a playdate.")
            if yes and (self.guests or self.queue):
                self.invites[peer] = invite
                raise PlaydateError("Your pet has visitors here: send them home first.")
            if yes and self.bedtime():
                yes = False
            if yes:   # (taken now, so a second Yes from another browser can't send it two places at once)
                now = self.mono()
                self.away = Away(peer, invite["matrix"], "joining", now, now)
        body = {"yes": bool(yes)}
        if yes:
            body["pet"] = self.my_pet()
        def undo():
            with self._lock:
                if yes and self.away is not None and self.away.host == peer and self.away.state == "joining":
                    self.away = None
        try:
            status, reply, _ = self._ask(peer, "POST", "/api/playdates/peer/answer", body)
        except (OSError, PlaydateError) as error:
            undo()
            if isinstance(error, PlaydateError):
                raise
            raise PlaydateError(f"Couldn't reach that Matrix ({error}).", 502) from error
        if status != 200:
            undo()
            raise PlaydateError(reply.get("error") or f"That Matrix said no ({status}).")
        if not yes:
            return {"state": "declined"}
        state = reply.get("state") if reply.get("state") in ("visiting", "queued") else "joining"
        with self._lock:
            now = self.mono()
            if self.away is not None and self.away.host == peer:
                self.away.state = "joining" if state == "visiting" else state
                self.away.heard = now
        return {"state": state}

    def come_home(self) -> None:
        """This owner brings its pet home."""
        with self._lock:
            away = self.away
            if away is None:
                raise PlaydateError("Your pet is at home.", 404)
            self._go_home("brought home")
        try:
            self._ask(away.host, "POST", "/api/playdates/peer/end", {"reason": "brought home"}, timeout=2.0)
        except (OSError, PlaydateError):
            pass

    def _go_home(self, why: str) -> None:
        away, self.away = self.away, None
        if away is not None and away.state == "visiting":
            self.home_at = (self.mono(), away.matrix)
            log.info("playdate: home from %s (%s)", away.matrix, why)

    def _beat(self, peer: str) -> None:
        try:
            status, reply, _ = self._ask(peer, "POST", "/api/playdates/peer/beat", {}, timeout=2.5)
        except (OSError, PlaydateError):
            return                                         # silence: LOST does the rest
        with self._lock:
            away = self.away
            if away is None or away.host != peer:
                return
            if status in (401, 403):
                self._go_home("unlinked")
                return
            if status != 200:
                return
            state = reply.get("state")
            if state in ("visiting", "queued"):
                away.heard = self.mono()
                if state == "visiting" and away.state != "visiting":
                    away.since = self.mono()
                away.state = state
            else:
                self._go_home(str(reply.get("reason") or "ended")[:40])

    # -- the clock ticks ---------------------------------------------------------------------------------------------
    def tick(self) -> None:
        """Once a second (run): time limits, bedtime, lost contact, the queue, beats, invites running out."""
        config = self.load()
        now_dt = self._now(config)
        late = bedtime(config, now_dt)
        allow = pets.playdate_settings(config)["allow"]
        beat, tell = None, []
        with self._lock:
            now = self.mono()
            for g in list(self.guests.values()) + list(self.queue):
                end = self.ends_at(g) if g.peer in self.guests else None
                why = ("bedtime" if late else "visitors off" if not allow else "lost touch" if now - g.heard > LOST
                       else "time" if end is not None and now >= end else None)
                if why and self._drop(g.peer, why) and why != "lost touch":
                    tell.append((g.peer, why))             # told now, not only on its next beat
            for peer, when in list(self.asking.items()):
                if now - when > ASK:
                    del self.asking[peer]
            for peer, (_, when) in list(self.ended.items()):
                if now - when > ENDED_KEPT:
                    del self.ended[peer]
            self.leaving = [x for x in self.leaving if now - x[2] < LEAVING_MOST]
            self.invites = {p: i for p, i in self.invites.items() if now - i["when"] <= ASK}
            if self.away is not None:
                if late:
                    away = self.away
                    self._go_home("bedtime")
                    tell.append((away.host, "bedtime"))
                elif now - self.away.heard > LOST:
                    self._go_home("lost touch")
                elif now - self.away.beat_at >= BEAT:
                    self.away.beat_at = now
                    beat = self.away.host
        jobs = [lambda peer=peer, why=why: self._ask(peer, "POST", "/api/playdates/peer/end", {"reason": why}, timeout=2.0)
                for peer, why in tell]
        if beat:
            jobs.append(lambda: self._beat(beat))
        if jobs:
            self._each(jobs, 3.0)

    def refresh(self) -> None:
        """Ask each linked Matrix what its pet is now and whether it takes visitors (for the Invite list), all of them
        side by side; and tell any unlinked here while it was off that it is (``unlink``)."""
        now = self.mono()
        jobs = []
        with self._lock:
            links = {p: dict(v) for p, v in self.links.items()}
            due = {p for p in links if now - self.hello.get(p, {}).get("at", -1e9) >= HELLO_EVERY}
            for p in due:
                self.hello.setdefault(p, {})["at"] = now   # (not asked again while this ask is on its way)
        here = {p["id"] for p in self.household()}
        for peer, link in links.items():
            if peer not in due or peer not in here:
                continue
            if link.get("gone"):
                jobs.append(lambda peer=peer: self._tell_unlinked(peer))
            elif not link.get("broken"):
                jobs.append(lambda peer=peer: self._hello(peer, now))
        if jobs:
            self._each(jobs, 3.0)

    def _hello(self, peer: str, now: float) -> None:
        try:
            status, reply, _ = self._ask(peer, "GET", "/api/playdates/peer/hello", timeout=2.0)
        except (OSError, PlaydateError):
            with self._lock:
                self.hello[peer] = {"at": now, "pet": self.hello.get(peer, {}).get("pet"), "reached": False}
            return
        if status == 200:
            with self._lock:
                self.hello[peer] = {"at": now, "pet": clean_pet(reply.get("pet")), "allow": reply.get("allow") is True,
                                    "away": reply.get("away") is True, "matrix": clean_name(reply.get("matrix")),
                                    "reached": True}

    def peer_hello(self) -> dict:
        s = self.settings()
        return {"matrix": self._name(), "pet": self.my_pet(), "allow": s["allow"],
                "away": self.away is not None and self.away.state == "visiting"}

    def run(self, stop: threading.Event) -> None:
        """The clock (tick, once a second) and the household's hellos each on their own thread, so asking a slow
        Matrix what its pet is never holds up a beat."""
        def hellos():
            while not stop.is_set():
                try:
                    self.refresh()
                except Exception:   # noqa: BLE001 - never let playdates stop anything else
                    log.exception("playdates hello failed")
                stop.wait(1.0)
        threading.Thread(target=hellos, daemon=True, name="playdates-hello").start()
        while not stop.is_set():
            try:
                self.tick()
            except Exception:   # noqa: BLE001 - never let playdates stop anything else
                log.exception("playdates tick failed")
            stop.wait(1.0)

    # -- what the page and the Pet screens see ------------------------------------------------------------------------
    def lights_out(self) -> str | None:
        """"22:00" when the pet's lights out ends a visit before this Matrix's sleep hours would (the card says so):
        the pet's own rule, kept. None when the sleep hours come first."""
        sleep = self.load().get("sleep") if isinstance(self.load().get("sleep"), dict) else {}
        start = sleep.get("from") if sleep.get("enabled", True) is not False else None
        try:
            h, m = (int(x) for x in str(start).split(":")[:2]) if start else (None, None)
        except ValueError:
            h, m = None, None
        if h is not None and (h * 60 + m) <= NIGHT[0] * 60 and h >= 12:
            return None                                    # its sleep hours begin by then
        return f"{NIGHT[0]:02d}:00"

    def status(self) -> dict:
        """Everything the Pet page's Playdates card shows (copies: the page adds the faces to them)."""
        with self._lock:
            now = self.mono()
            household = []
            for p in sorted(self.household(), key=lambda p: clean_name(p.get("name")).lower()):
                link, hello = self.linked(p["id"]), self.hello.get(p["id"], {})
                state = ("here" if p["id"] in self.guests else "queued" if any(g.peer == p["id"] for g in self.queue)
                         else "asked" if p["id"] in self.asking else "")
                household.append({"id": p["id"], "name": clean_name(p.get("name")) or p["id"],
                                  "linked": link is not None and not link.get("broken"),
                                  "broken": bool(link and link.get("broken")), "pet": _copy(hello.get("pet")),
                                  "allow": hello.get("allow"), "away": hello.get("away"), "state": state})
            here = [{"id": g.peer, "matrix": g.matrix, "pet": _copy(g.pet), "since": round(now - g.since),
                     "left": None if self.ends_at(g) is None else max(0, round(self.ends_at(g) - now))}
                    for g in self.guests.values()]
            waiting = [{"id": g.peer, "matrix": g.matrix, "pet": _copy(g.pet)} for g in self.queue]
            away = None if self.away is None else {"id": self.away.host, "matrix": self.away.matrix, "state": self.away.state,
                                                    "since": round(now - self.away.since)}
            invites = [{"id": p, "matrix": i["matrix"]} for p, i in self.invites.items()]
        return {"me": self.me, "settings": self.settings(), "pet": self.my_pet(), "bedtime": self.bedtime(),
                "lights_out": self.lights_out(), "household": household, "here": here, "waiting": waiting,
                "away": away, "invites": invites, "most": MAX_GUESTS + 1, "queue_most": QUEUE_MOST}

    def walked_out(self, peer: str) -> None:
        """The host's Pet screen has drawn ``peer``'s pet out of the door (or never had it in its room): forgotten."""
        with self._lock:
            self.leaving = [x for x in self.leaving if x[0] != peer]

    def view(self) -> dict:
        """What a Pet screen draws now: the visitors (``guests``: id, pet, wave), the ones walking out, whether this
        Matrix's own pet is out (``away``: the host Matrix's name) and when it came home (``home_at``). Times are
        the wall clock's (the screens run on it), worked out from the monotonic ones."""
        with self._lock:
            now, wall = self.mono(), self.clock()

            def at(t):
                return wall - (now - t)
            guests = []
            for g in self.guests.values():
                end = self.ends_at(g)
                guests.append({"id": g.peer, "pet": g.pet, "since": at(g.since),
                               "wave": end is not None and end - now <= WAVE})
            away = self.away.matrix if self.away is not None and self.away.state == "visiting" else None
            return {"guests": guests, "leaving": [(p, pet, at(t)) for p, pet, t in self.leaving], "away": away,
                    "home_at": at(self.home_at[0]) if self.home_at else None, "now": wall}


def _copy(pet):
    return dict(pet) if isinstance(pet, dict) else pet


def proof(key: str, nonce: str, asker: str, prover: str) -> str:
    """What Matrix ``prover`` answers Matrix ``asker``'s challenge ``nonce`` with (``key``: the hash of the token
    ``asker`` gave it; ``asker`` keeps that hash as the paired device)."""
    return hmac.new(key.encode(), f"{nonce}:{asker}:{prover}".encode(), hashlib.sha256).hexdigest()


REASONS = ("sent home", "brought home", "time", "bedtime", "lost touch", "visitors off", "unlinked", "ended")

_current: Service | None = None


def install(service: Service | None) -> None:
    global _current
    _current = service


def current() -> Service | None:
    return _current
