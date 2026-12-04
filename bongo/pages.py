"""A module's own page on the dashboard (module API 3: bongo-module.json "abilities": {"page": {"file": "page.html",
"title": "Drawing wall"}}; docs/MODULES.md, "A page on the dashboard").

The page is one HTML file of the module's (CSS and JS inside it, at most 256 KB). The dashboard shows it at
/m/<module id>, to paired browsers only, in a frame kept apart from everything else, and passes messages between
it and the module's background task. This file is the Matrix's half of that: which pages are open, the limits on
what crosses, and the frame's own headers. Nothing here knows what any module is for.

What keeps a page (or a module) to its own (the page is the biggest thing a module brings onto the dashboard):

- The frame's document comes with ``CSP`` as a header: ``sandbox allow-scripts`` (so it runs in an origin of its own
  that matches nothing: no cookies, no storage of the dashboard's, no same-origin calls, no forms, pop-ups, modals or
  top navigation, even when the file is opened on its own), nothing loaded from anywhere (``default-src 'none'``,
  ``connect-src 'none'``: no fetch, XHR, WebSocket or EventSource, to the Matrix or anywhere else), and only the
  dashboard may frame it. The dashboard's ``<iframe>`` is sandboxed the same way (bongo/web/static/js/modframe.js).
- The page can only ``postMessage`` its parent. The dashboard takes a message only from its own frame's window
  (``event.source``), never by origin (the frame's is "null"), and sends it here with the page's own token: the
  token was given to that browser's connection only, and names the module the page belongs to. A page can't name
  another module: it never says which module it is, the dashboard does, and the token must match.
- Page to module: JSON, at most ``MOST_IN`` bytes, ``IN_BROWSER`` a second from one browser and ``IN_MODULE`` for a
  module. Module to page: at most ``MOST_OUT`` bytes, ``OUT_MODULE`` a second for a module. Over a limit a message is
  dropped, never an error to the other side.
- What a module sends goes only to its own pages (``Hub.deliver`` is given the module's id by the Matrix, never by the
  module); ``to`` picks among those only.
- A module sees a browser as {"device": an id made for that module only (an HMAC of the browser's pairing with the
  module's id: the same each time, of no use to another module or to the Matrix's API), "name": its paired name}.
- A browser that is unpaired has its pages closed; a module switched off or removed has its pages told so and closed.

What it can't stop: the page runs in the owner's browser, and a browser lets a page reach the internet in ways no
header fully closes: WebRTC (``webrtc 'block'`` is in the CSP, but Chromium 153 ignores it and gathers candidates),
and a page navigating its own frame (the dashboard closes it on the second load, but the request has gone; one
answered "204 No Content" doesn't even load, so the page stays open); tests/test_module_page_browser.py records
each. So a module with a page is taken as able to pass on anything it knows: it needs a second tick at install
(``abilities.PAGE_TICK``), and it may keep no secrets and have no home-network address and no hardware
(``abilities.page_conflict``, checked at import and again here: ``refused``).
"""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import secrets
import threading
import time

MOST_FILE = 256 << 10            # bytes of the page's HTML file
MOST_IN = 2048                   # bytes of one message from a page, as JSON in UTF-8
MOST_OUT = 8192                  # bytes of one message to a page
IN_BROWSER = (20.0, 20.0)        # messages a second from one browser (to every page it has open), and at once
IN_MODULE = (60.0, 60.0)         # ...to one module, from all browsers together; each browser with its page open has
#                                  a fair share of that (60 a second between them), so a few busy ones can't starve another
OUT_MODULE = (10.0, 20.0)        # messages a second one module may send (each counts once, however many pages get it)
MOST_OPEN_BROWSER = 4            # pages one browser may have open at once (every module's together); one per module:
#                                  opening a module's page again (a reload, another tab) closes the browser's older one
MOST_OPEN = 12                   # pages open on the Matrix at once (each holds a connection of the dashboard's)
MOST_QUEUED = 64                 # messages waiting for one page (a slow phone): any more are dropped
MOST_INBOX_BROWSER = 32          # messages from one browser waiting for a module's background task: any more are
#                                  dropped (as too fast), so one busy browser can't crowd out the others
MOST_INBOX = MOST_INBOX_BROWSER * MOST_OPEN_BROWSER * 2   # ...and from all browsers together, for one module
MOST_LIFE = 4 * 12               # pages opening and closing waiting for a module: never dropped (a pair for one
#                                  browser that the module never heard cancels out once there are this many)
MOST_EVENTS = 64                 # events handed to a module in one call (bongo/sandbox/host.py MOST_PAGE_EVENTS)
HEARTBEAT = 15.0                 # s between keep-alives on a page's connection (and checks that its browser is paired)
SLOW_EVERY = 1.0                 # s at least between two "slow down" notes to one page

# The frame's document is served with these (bongo/web/__init__.py). ``sandbox`` here holds even if the file is
# opened on its own, outside the dashboard's frame.
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
       "media-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; child-src 'none'; "
       "worker-src 'none'; manifest-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; "
       "frame-ancestors 'self'; webrtc 'block'; sandbox allow-scripts")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
           "Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin", "X-Frame-Options": "SAMEORIGIN",
           "Permissions-Policy": "camera=(), microphone=(), geolocation=(), usb=(), serial=(), bluetooth=(), hid=(), "
                                 "payment=(), midi=(), display-capture=(), clipboard-read=(), clipboard-write=(), "
                                 "fullscreen=(), publickey-credentials-get=(), screen-wake-lock=()"}


class Full(Exception):
    """No room for another page just now: the words say why."""


class Bucket:
    """``rate`` a second, ``burst`` at once."""

    def __init__(self, rate: float, burst: float, clock):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens, self.at = burst, clock()

    def take(self) -> bool:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + max(0.0, now - self.at) * self.rate)
        self.at = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


def refused(info: dict) -> str | None:
    """Why an installed module's page may not be shown, or None: its owner never ticked "Let its page run in my
    browser" (``page_agreed``), or it asks for something a page can't go with (``abilities.page_conflict``: declared
    secrets, a home-network address, hardware). Checked at import, and again here, from what the module list on the
    SD card records (it can't see what the module's code does: a key typed into a plain text field isn't a declared
    secret)."""
    from bongo import abilities
    if not isinstance(info, dict):
        return "it isn't installed"
    agreed = info.get("page_agreed")
    if (info.get("abilities") or {}).get("page") and not (isinstance(agreed, dict) and agreed.get("at")):
        return "its page was never agreed to"   # (its second tick at install, as for direct access to hardware)
    described = info.get("described") if isinstance(info.get("described"), dict) else {}
    secrets = [*(described.get("secrets") or []),
               *(n for s in (described.get("styles") or {}).values() if isinstance(s, dict) for n in s.get("secrets") or ())]
    return abilities.page_conflict(info.get("abilities") or {}, secrets)


def plain(data):
    """``data`` as compact JSON text, or None if it isn't JSON (NaN, infinity, nested too deep, not JSON at all)."""
    try:
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None


def sender_for(module_id: str, device: dict) -> dict:
    """What a module is told of a paired browser: an id for it made for this module only, and its paired name."""
    key = str(device.get("hash") or device.get("id") or "").encode()
    tag = hmac.new(key, f"bongo-page:{module_id}".encode(), hashlib.sha256).hexdigest()[:16]
    return {"device": tag, "name": str(device.get("name") or "Browser")[:40]}


class Page:
    """One open page: one connection of one paired browser, for one module."""

    def __init__(self, module_id: str, device: dict):
        self.token = secrets.token_urlsafe(24)
        self.module_id, self.device_id = module_id, str(device.get("id"))
        self.sender = sender_for(module_id, device)
        self.queue: collections.deque = collections.deque()
        self.closed = False
        self.off = False          # its module was switched off or removed: the page is told so
        self.replaced = False     # the same browser opened the module's page again: this one is told so and closes
        self.slow_at = -1e9       # when it was last told it sent too fast


class Hub:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.cond = threading.Condition()
        self.pages: dict[str, Page] = {}
        self.inbox: dict[str, collections.deque] = {}   # module -> its pages' messages: (n, browser, event)
        self.life: dict[str, collections.deque] = {}    # module -> its pages opening and closing: (n, browser, event)
        self.held = collections.Counter()               # (module, browser) -> its messages waiting in the inbox
        self.n = 0                                      # (the order of events across both)
        self.in_browser: dict[str, Bucket] = {}
        self.in_module: dict[str, Bucket] = {}
        self.in_share: dict[tuple, Bucket] = {}   # (module, browser) -> its fair share of the module's 60 a second
        self.out_module: dict[str, Bucket] = {}
        self.dropped = collections.Counter()   # (module, why) -> how many: for the tests and the log, never the page
        self._taken: dict[str, list] = {}       # module -> what its last ``take`` handed out (``put_back``)
        self.nudge = lambda module_id: None    # set by bongo/sandbox/background.py: a module has something waiting

    # -- pages opening and closing ----------------------------------------------------------------------------
    def open(self, module_id: str, device: dict) -> Page:
        """A new page of ``module_id`` for this browser. Its older page of the same module, if any (a reload leaves
        one until its connection is found dead), is closed first and told it was replaced."""
        with self.cond:
            for old in [p for p in self.pages.values()
                        if p.module_id == module_id and p.device_id == str(device.get("id")) and not p.closed]:
                old.replaced = True
                self._close(old)
            live = [p for p in self.pages.values() if not p.closed]
            if len(live) >= MOST_OPEN:
                raise Full("Too many module pages are open on this Matrix just now: close one and try again.")
            if sum(p.device_id == str(device.get("id")) for p in live) >= MOST_OPEN_BROWSER:
                raise Full(f"This browser has {MOST_OPEN_BROWSER} module pages open already: close one and try again.")
            page = Page(module_id, device)
            self.pages[page.token] = page
            self._life(page, "opened")
        self.nudge(module_id)
        return page

    def close(self, page: Page) -> None:
        with self.cond:
            told = self._close(page)
        if told:
            self.nudge(page.module_id)

    def _close(self, page: Page) -> bool:
        """(Under the lock.) True if its module is to hear of it."""
        if self.pages.pop(page.token, None) is None:
            return False
        page.closed = True
        self.cond.notify_all()
        if page.off:              # (its module is off: nothing is waiting to hear)
            return False
        self._life(page, "closed")
        return True

    def shut(self, module_id: str) -> None:
        """The module was switched off or removed: its pages are told, and closed once they have heard."""
        with self.cond:
            for page in self.pages.values():
                if page.module_id == module_id:
                    page.off = True
            self._forget(module_id)
            self.cond.notify_all()

    def shut_device(self, device_id: str) -> None:
        """A browser was unpaired: its pages close now, and their modules hear so."""
        with self.cond:
            told = {page.module_id for page in list(self.pages.values())
                    if page.device_id == str(device_id) and self._close(page)}
        for module_id in told:
            self.nudge(module_id)

    def open_pages(self, module_id: str) -> list[dict]:
        """The senders of the pages open now for a module, one per page (a module process started afresh is told of each)."""
        with self.cond:
            return [dict(p.sender) for p in self.pages.values() if p.module_id == module_id and not p.closed]

    def find(self, token, module_id: str, device_id: str) -> Page | None:
        """The open page with this token, if it is this browser's page of this module."""
        with self.cond:
            page = self.pages.get(token) if isinstance(token, str) else None
            if page is None or page.closed or page.module_id != module_id or page.device_id != str(device_id):
                return None
            return page

    def close_token(self, token, module_id: str, device_id: str) -> bool:
        """The dashboard says this browser's page has gone (the tab was closed or left): closed now, not when its
        connection is next found dead."""
        page = self.find(token, module_id, device_id)
        if page is None:
            return False
        self.close(page)
        return True

    # -- a page to its module ---------------------------------------------------------------------------------
    def message(self, page: Page, data) -> str:
        """``data`` from a page, for its module: "ok", or why it was dropped ("rate": too fast; "size": over 2 KB, or
        not JSON; "gone": the page is closed). Never raises."""
        text = plain(data)
        with self.cond:
            if page.closed or page.off or self.pages.get(page.token) is not page:
                return "gone"
            browser = self.in_browser.setdefault(page.device_id, Bucket(*IN_BROWSER, self.clock))
            if not browser.take():
                return self._dropped(page.module_id, "rate", page)
            if text is None or len(text.encode("utf-8")) > MOST_IN:
                return self._dropped(page.module_id, "size")
            browsers = len({p.device_id for p in self.pages.values() if p.module_id == page.module_id and not p.closed}) or 1
            share = self.in_share.setdefault((page.module_id, page.device_id), Bucket(*IN_MODULE, self.clock))
            share.rate = share.burst = IN_MODULE[0] / browsers   # (its fair share, as the browsers come and go)
            if not share.take():
                return self._dropped(page.module_id, "rate", page)
            module = self.in_module.setdefault(page.module_id, Bucket(*IN_MODULE, self.clock))
            if not module.take():
                return self._dropped(page.module_id, "rate", page)
            if not self._event(page, {"kind": "message", "sender": dict(page.sender), "data": json.loads(text)}):
                return self._dropped(page.module_id, "rate", page)
        self.nudge(page.module_id)
        return "ok"

    def _event(self, page: Page, event: dict) -> bool:
        """(Under the lock.) A message for a page's module, if its browser (and the module) have room waiting."""
        box = self.inbox.setdefault(page.module_id, collections.deque())
        if self.held[(page.module_id, page.device_id)] >= MOST_INBOX_BROWSER or len(box) >= MOST_INBOX:
            self.dropped[(page.module_id, "inbox")] += 1
            return False
        self.n += 1
        box.append((self.n, page.device_id, event))
        self.held[(page.module_id, page.device_id)] += 1
        return True

    def _life(self, page: Page, kind: str) -> None:
        """(Under the lock.) A page opening or closing, for its module: never dropped. Should a module not take them
        (its process resting after a fault) while pages come and go, a page it never heard open and then close is
        dropped as a pair: it never knew of it."""
        box = self.life.setdefault(page.module_id, collections.deque())
        if len(box) >= MOST_LIFE:
            kept, opened = [], {}
            for item in box:
                device, event = item[1], item[2]
                if event["kind"] == "opened":
                    opened[(device, event["sender"]["device"])] = len(kept)
                elif event["kind"] == "closed" and (device, event["sender"]["device"]) in opened:
                    kept[opened.pop((device, event["sender"]["device"]))] = None
                    continue
                kept.append(item)
            box.clear()
            box.extend(i for i in kept if i is not None)
        self.n += 1
        box.append((self.n, page.device_id, {"kind": kind, "sender": dict(page.sender)}))

    def _forget(self, module_id: str) -> None:
        self.inbox.pop(module_id, None)
        self.life.pop(module_id, None)
        for key in [k for k in self.held if k[0] == module_id]:
            del self.held[key]

    def _dropped(self, module_id: str, why: str, page: Page | None = None) -> str:
        self.dropped[(module_id, why)] += 1
        if page is not None and why == "rate" and self.clock() - page.slow_at >= SLOW_EVERY:
            page.slow_at = self.clock()
            if len(page.queue) < MOST_QUEUED:
                page.queue.append({"type": "slow"})       # (the page may say so to whoever is using it)
                self.cond.notify_all()
        return why

    def waiting(self, module_id: str) -> bool:
        with self.cond:
            return bool(self.inbox.get(module_id)) or bool(self.life.get(module_id))

    def take(self, module_id: str, most: int = MOST_EVENTS) -> list[dict]:
        """The events waiting for a module, oldest first, pages opening and closing among its pages' messages (at
        most ``most``; the rest stay for the next call)."""
        with self.cond:
            box, life = self.inbox.get(module_id) or collections.deque(), self.life.get(module_id) or collections.deque()
            out = []
            while len(out) < most and (box or life):
                source = life if life and (not box or life[0][0] < box[0][0]) else box
                n, device, event = source.popleft()
                if source is box:
                    self.held[(module_id, device)] -= 1
                    self.held += collections.Counter()     # (drops the counts that reach 0)
                out.append((n, device, event))
            self._taken[module_id] = out
            return [event for _, _, event in out]

    def drop(self, module_id: str) -> None:
        """Everything waiting for a module, gone (it may not have its page: bongo/sandbox/background.py)."""
        with self.cond:
            self._forget(module_id)

    def put_back(self, module_id: str, events: list[dict]) -> None:
        """The events of the last ``take`` that couldn't be handed over (its process was busy): first in line again.
        Messages only as far as their browser has room; pages opening and closing always."""
        with self.cond:
            taken = {id(event): (n, device) for n, device, event in self._taken.pop(module_id, [])}
            box = self.inbox.setdefault(module_id, collections.deque())
            life = self.life.setdefault(module_id, collections.deque())
            for event in reversed(events):
                n, device = taken.get(id(event), (0, ""))
                if event.get("kind") in ("opened", "closed"):
                    life.appendleft((n, device, event))
                elif self.held[(module_id, device)] < MOST_INBOX_BROWSER:
                    box.appendleft((n, device, event))
                    self.held[(module_id, device)] += 1

    # -- a module to its pages --------------------------------------------------------------------------------
    def deliver(self, module_id: str, items) -> int:
        """What a module's background task sent (``Page.send``): to its own pages only. How many messages went."""
        if not isinstance(items, list):
            return 0
        sent = 0
        with self.cond:
            bucket = self.out_module.setdefault(module_id, Bucket(*OUT_MODULE, self.clock))
            for item in items[:64]:
                if not isinstance(item, dict) or "data" not in item:
                    continue
                text = plain(item["data"])
                if text is None or len(text.encode("utf-8")) > MOST_OUT:
                    self.dropped[(module_id, "out size")] += 1
                    continue
                to = item.get("to")
                if to is not None and not isinstance(to, str):
                    continue
                if not bucket.take():
                    self.dropped[(module_id, "out rate")] += 1
                    continue
                message = {"type": "message", "data": json.loads(text)}
                for page in self.pages.values():
                    if page.module_id != module_id or page.closed or (to is not None and page.sender["device"] != to):
                        continue
                    if len(page.queue) >= MOST_QUEUED:
                        self.dropped[(module_id, "queue")] += 1
                        continue
                    page.queue.append(message)
                sent += 1
            self.cond.notify_all()
        return sent

    def wait(self, page: Page, timeout: float) -> list[dict] | None:
        """What is waiting for a page (waiting up to ``timeout`` for something): [] on a quiet spell, None once the
        page is closed. A module switched off gives {"type": "off"} last."""
        with self.cond:
            if not page.queue and not page.closed and not page.off:
                self.cond.wait(timeout)
            if page.replaced:
                page.replaced = False
                return [{"type": "replaced"}]
            if page.closed:
                return None
            out = list(page.queue)
            page.queue.clear()
            if page.off:
                out.append({"type": "off"})
                page.closed = True
            return out


HUB = Hub()
