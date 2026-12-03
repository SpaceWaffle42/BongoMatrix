"""Pop-ups in a module's own look, and looks that are for the panel only (docs/MODULES.md, "Pop-ups in your
module's own look").

A background task asks for a pop-up with ``self.panel.message(text, title=, seconds=, look="note", data={...})``
(bongo/controls.py checks it). It is pushed like any message, as a ``PopupEntry``: the player builds a ``Popup``,
which draws the module's own style ``look`` with ``ctx.popup`` set to ``data``. If that look can't be built, raises,
gives a frame of the wrong size or takes too long over one, the pop-up carries on as the plain message instead (the
same screen Show on the Matrix makes of ``title`` and ``text``), for as long as those words take to read. Nothing a
look does can keep the panel for more than ``MOST_SECONDS`` in all. The words are never shown on the web: whatever
the look was, a pop-up showing its words is private.

``Style.private``: what such a style draws is for the panel only. The live picture (the dashboard and the hub), the
dashboard's preview and the import review get ``stand_in`` (a padlock) in its place, the status says only its module
and look, and what went wrong in it is logged without its words.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import time

from PIL import Image, ImageDraw

from bongo.player import Entry

log = logging.getLogger("bongo.popups")
_clock = time.monotonic   # (the tests' own clock in their place)

POPUP_FPS = 20          # frames a second a pop-up is shown at; a look with a lower ``fps`` is drawn at its own rate
LOOK_WAIT = 2.0         # s one frame of a look may take before the pop-up gives up on it (as an imported frame's wait)
MOST_SECONDS = 30.0     # s a pop-up may keep the panel in all, a look still busy or its words included
MOST_DATA = 2048        # bytes of ``data``, as JSON in UTF-8 (2 KB)
READ_FROM, READ_EACH = 3.0, 0.25    # s to read the words if the look fails: a start, and each character...
READ_LEAST, READ_MOST = 5.0, 20.0   # ...never less than 5 s, never more than 20 (a module keeps its words short)


def flag(style, name: str) -> bool:
    """A style's ``private`` (or ``popup_only``), never raising: a broken one counts as True for ``private`` (the
    safe side: kept off the web) and False for anything else."""
    try:
        return bool(getattr(style, name, False))
    except Exception:
        return name == "private"


def is_private(style) -> bool:
    return flag(style, "private")


def reading_seconds(title: str, text: str) -> float:
    """How long a pop-up's words are shown when its look failed: long enough to read them (READ_LEAST to READ_MOST),
    whatever time the look was given."""
    return round(min(READ_MOST, max(READ_LEAST, READ_FROM + READ_EACH * (len(title or "") + len(text or "")))), 1)


def stand_in(size: tuple[int, int]) -> Image.Image:
    """What the web is shown of a private look: a padlock in the middle of a dark panel of ``size``, twice the size on
    a panel 64 or more each way."""
    w, h = size
    img = Image.new("RGB", (w, h), (8, 8, 12))
    k = 2 if min(w, h) >= 64 else 1
    lw, lh = 9 * k, 11 * k
    x, y = (w - lw) // 2, (h - lh) // 2
    d = ImageDraw.Draw(img)
    steel, body, hole = (150, 150, 160), (196, 160, 64), (40, 30, 10)
    d.rectangle((x + 2 * k, y, x + 7 * k - 1, y + k - 1), fill=steel)                 # the shackle
    d.rectangle((x + k, y + k, x + 2 * k - 1, y + 5 * k - 1), fill=steel)
    d.rectangle((x + 7 * k, y + k, x + 8 * k - 1, y + 5 * k - 1), fill=steel)
    d.rectangle((x, y + 5 * k, x + lw - 1, y + lh - 1), fill=body)                     # the body
    d.rectangle((x + 4 * k, y + 7 * k, x + 5 * k - 1, y + 9 * k - 1), fill=hole)       # the keyhole
    return img


class PopupEntry(Entry):
    """A pop-up, pushed like any message. Not a dataclass of its own: what the status says of it (``asdict``) is only
    an Entry's fields, which hold its module and look and nothing it was given (``data``, ``fallback``)."""

    data: dict | None = None
    fallback: Entry | None = None     # the plain message: shown if the look fails
    reading: float = READ_LEAST       # s the plain message is up for, if it comes to that

    def build(self, modules, ctx) -> "Popup":
        return Popup(self, modules, ctx)


def popup_entry(module: str, look: str, seconds: float, data: dict | None, fallback: Entry, title: str = "",
                text: str = "") -> PopupEntry:
    """The pushed entry for a pop-up of ``module`` in its style ``look`` (``data``: a copy, as JSON keeps it)."""
    entry = PopupEntry(module, look, float(seconds))
    entry.data = None if data is None else json.loads(json.dumps(data))
    entry.fallback, entry.reading = fallback, reading_seconds(title, text)
    return entry


class LookFailed(Exception):
    pass


class Popup:
    """What the player plays for a ``PopupEntry``: the module's look, or its words if the look fails. Behaves as a
    ``bongo.module.Style`` (``render``, ``finished``, ``busy``, ``hand_over_at``, ``fps``, ``private``)."""

    fps = POPUP_FPS
    stay = False                       # (a pop-up never keeps the panel for something live)
    once = looping = False

    def __init__(self, entry: PopupEntry, modules: dict, ctx):
        self.entry, self.modules, self.ctx, self.settings = entry, modules, ctx, {}
        self.most_overrun = max(0.0, MOST_SECONDS - float(entry.seconds))   # (its time and any overrun: 30 s in all)
        self.hand_over_at = None
        self.look = self.plain = None
        self.plain_until = self.plain_ends = 0.0
        self.last, self.last_at = None, -1e9
        self.failed = None             # why the look was given up on (None: it wasn't)
        self.done = False
        module = modules.get(entry.module)
        self.secret = flag(getattr(module, "styles", {}).get(entry.style), "private")   # (as the class says, until it draws)
        ctx.popup = entry.data
        try:
            look = module.create(entry.style, {}, ctx)
            if flag(look, "failed"):            # (an imported look whose process didn't start it)
                raise LookFailed("it didn't start")
            self.look = look
            self.secret = self.secret or is_private(look)
        except Exception as error:   # noqa: BLE001 - whatever a look does, its words still get through
            self._give_up(error)

    # -- what the player reads --------------------------------------------------------------------------------
    @property
    def private(self) -> bool:
        """Private once its look has said so (class or frame), for the rest of the pop-up: its words too."""
        if self.look is not None and is_private(self.look):
            self.secret = True
        return self.secret

    @property
    def finished(self) -> bool:
        if self.done:
            return True
        if self.plain is not None:
            now = _clock()
            return now >= self.plain_ends or (now >= self.plain_until and not flag(self.plain, "busy"))
        return self.look is None or flag(self.look, "finished")

    @property
    def busy(self) -> bool:
        if self.plain is not None:
            return not self.finished           # (its words have their own time, past the look's)
        return self.look is not None and flag(self.look, "busy")

    @property
    def shown_as(self) -> str:
        """"look" or "words": what the panel is showing (for tests and the log)."""
        return "words" if self.plain is not None or self.failed else "look"

    def act(self, name: str) -> None:
        if self.look is not None:
            self.look.act(name)

    def press(self, name: str) -> None:
        if self.look is not None:
            self.look.press(name)

    def render(self, now):
        if self.look is not None:
            try:
                return self._look_frame(now)
            except Exception as error:  # noqa: BLE001
                if is_private(self.look):       # (said in the very render that failed: its error is private too)
                    self.secret = True
                self._give_up(error)
        if self.plain is not None:
            try:
                return self.plain.render(now)
            except Exception as error:  # noqa: BLE001 - the words failing too: the pop-up is over
                self._log("its words couldn't be shown either", error)
                self.plain, self.done = None, True
        return self.ctx.canvas()

    def _look_frame(self, now):
        look = self.look
        started = _clock()
        pace = 1 / max(1, min(POPUP_FPS, int(getattr(look, "fps", POPUP_FPS) or POPUP_FPS)))
        if self.last is not None and started - self.last_at < pace - 1e-3:
            return self.last                    # (a slower look: drawn at its own rate, shown at the pop-up's)
        look.hand_over_at = self.hand_over_at
        img = look.render(now)
        took = _clock() - started
        if flag(look, "failed"):
            raise LookFailed("it stopped answering")
        if not isinstance(img, Image.Image) or img.size != (self.ctx.width, self.ctx.height):
            raise LookFailed("a frame of the wrong size")
        if took > LOOK_WAIT:
            raise LookFailed(f"a frame took {took:.1f} s")
        if is_private(look):
            self.secret = True
        self.last, self.last_at = img if img.mode == "RGB" else img.convert("RGB"), started
        return self.last

    def _give_up(self, error) -> None:
        """The look failed: the plain message from here, for its own reading time (within the 30 s), and private: a
        look may say it is private only once it has started, and its words say the same as it would have."""
        self.look, self.last = None, None
        self.secret = True
        self.failed = type(error).__name__ if not isinstance(error, LookFailed) else str(error)
        self._log("showing its words instead", error)
        fallback = self.entry.fallback
        if fallback is None:
            self.done = True
            return
        try:
            self.plain = fallback.build(self.modules, dataclasses.replace(self.ctx, popup=None))
        except Exception as error2:  # noqa: BLE001
            self._log("its words couldn't be shown either", error2)
            self.done = True
            return
        start = _clock()
        self.plain_until = start + self.entry.reading
        self.plain_ends = start + READ_MOST             # (a banner still scrolling: kept to the end of its line, at most)

    def _log(self, what: str, error) -> None:
        """One line, never with a private look's words in it (only the kind of error)."""
        where = f"{self.entry.module}/{self.entry.style}"
        if self.secret or isinstance(error, LookFailed):
            said = str(error) if isinstance(error, LookFailed) else type(error).__name__
            log.warning("pop-up %s: its look failed (%s); %s", where, said, what)
        else:
            log.warning("pop-up %s: its look failed (%s: %s); %s", where, type(error).__name__, str(error)[:200], what)
