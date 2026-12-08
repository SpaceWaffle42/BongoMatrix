"""Imported modules in the Matrix's Logs: every line about one, and everything it prints or logs, is logged under
``bongo.imported.<its id>``, so the Logs page shows its id as the line's source and its search finds all of its lines.

Two kinds of line, kept apart:

- The Matrix's own lines about a module (its process started, stopped or crashed, its background task started or
  failed, a site refused, its status line changed, its settings saved): each said once per change, never once per
  tick or frame. Those that are warnings go to the card's events log like any other (bongo/events.py).
- What the module itself prints or logs (``print``, stderr, Python ``logging`` and its uncaught exceptions with their
  traceback; bongo/sandbox/host.py hands them over): marked ``module_output``, at most ``MOST_LINES`` a minute for each
  module (then one "... N lines skipped" line), each cut at ``MOST_LINE`` characters (a traceback at ``MOST_TRACE``),
  with its secrets blanked out. These are kept in memory only, in a ring of their own on the Logs page (bongo/web), so
  a chatty module can neither push the Matrix's own lines out of the Logs nor write to the SD card.

What a private look (``Style.private``) or a pop-up prints is withheld in the module's own process before it gets
here (bongo/sandbox/host.py); the error of one is never logged in words (bongo/sandbox/remote.py).
"""
from __future__ import annotations

import logging
import re
import threading
import time

NAMESPACE = "bongo.imported"
MOST_LINES = 30          # lines of a module's own output logged a minute (the rest are counted and said as skipped)
WINDOW = 60.0            # s
MOST_LINE = 300          # characters of one line of its output
MOST_TRACE = 2000        # characters of a traceback (its end, where the error is)
MOST_KEYS = 512          # (module, what) pairs a rate limit remembers
clock = time.monotonic   # (the tests move time on by hand)


def logger(module_id: str) -> logging.Logger:
    """The logger for the Matrix's lines about ``module_id`` and for what it prints."""
    return logging.getLogger(f"{NAMESPACE}.{module_id}")


def module_of(name: str) -> str | None:
    """The module id a logger name is for (``bongo.imported.garage_door`` -> "garage_door"), or None for any other logger."""
    prefix = NAMESPACE + "."
    if not isinstance(name, str) or not name.startswith(prefix):
        return None
    return name[len(prefix):] or None


def _clean(module_id: str, text: str) -> str:
    """``text`` with the module's saved secrets and any secret a screen was handed blanked out (before it is cut, so a
    cut can't leave half of one)."""
    from bongo import private, standins
    try:
        text = private.hide(module_id.removeprefix("try-"), text)
        return standins.blank(text, standins.secrets_now())
    except Exception:   # noqa: BLE001 - (a secrets file that can't be read: the record factory blanks what it can)
        return str(text)


_CONTROL = re.compile("[" + re.escape("".join(map(chr, (*range(0x20), *range(0x7f, 0xa0), 0x2028, 0x2029)))) + "]+")


def one_line(text: str) -> str:
    """``text`` on one line: line breaks and other control characters become one space (so what a module prints can
    never look like a line of the Matrix's own, in the Logs or in Download logs)."""
    return _CONTROL.sub(" ", str(text)).strip()


def cut(text: str, most: int = MOST_LINE) -> str:
    return text if len(text) <= most else text[:most - 1] + "…"


def cut_trace(text: str) -> str:
    return text if len(text) <= MOST_TRACE else "…" + text[-(MOST_TRACE - 1):]


class Every:
    """At most one line per key every ``seconds``: ``due(key)`` says whether to say it now, and how many times it was
    kept quiet since it was last said (``(True, 3)``, or ``(False, 0)``)."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.said: dict = {}      # key -> [when last said, times kept quiet since]
        self.lock = threading.Lock()

    def due(self, key) -> tuple[bool, int]:
        now = clock()
        with self.lock:
            one = self.said.get(key)
            if one is not None and now - one[0] < self.seconds:
                one[1] += 1
                return False, 0
            quiet = one[1] if one else 0
            self.said.pop(key, None)
            self.said[key] = [now, 0]
            while len(self.said) > MOST_KEYS:
                del self.said[next(iter(self.said))]
            return True, quiet

    def forget(self, key) -> None:
        with self.lock:
            self.said.pop(key, None)


class Allowance:
    """At most ``most`` lines for each key (a module) every ``window`` seconds. ``take(key)`` says whether this one may be
    said, and how many were left out in the window before (to say once, with the first one let through again)."""

    def __init__(self, most: int, window: float):
        self.most, self.window = most, window
        self.state: dict = {}     # key -> [window start, said, left out]
        self.lock = threading.Lock()

    def take(self, key) -> tuple[bool, int]:
        now = clock()
        with self.lock:
            one = self.state.get(key)
            left_out = 0
            if one is None or now - one[0] >= self.window:
                left_out = one[2] if one else 0
                one = self.state[key] = [now, 0, 0]
                while len(self.state) > MOST_KEYS:
                    del self.state[next(iter(self.state))]
            if one[1] >= self.most:
                one[2] += 1
                return False, 0
            one[1] += 1
            return True, left_out


def again(quiet: int) -> str:
    """" (and 3 more times since)", for a line said again after a rate limit kept it quiet."""
    return f" (and {quiet} more time{'' if quiet == 1 else 's'} since)" if quiet else ""


_LEVELS = (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR)


def level_of(value) -> int:
    """A level a module's own ``logging`` record said, as one of the usual four (CRITICAL counts as ERROR)."""
    if not isinstance(value, int) or isinstance(value, bool):
        return logging.INFO
    return max([lv for lv in _LEVELS if lv <= value] or [logging.DEBUG])


class Output:
    """One module's own output on its way to the Logs: at most ``MOST_LINES`` a minute, the rest counted and said (with
    its next line, at the end of the minute, or when its process ends, whichever comes first)."""

    def __init__(self, module_id: str):
        self.module_id = module_id
        self.log = logger(module_id)
        self.lock = threading.Lock()
        self.window, self.count, self.skipped = clock(), 0, 0
        self.timer = None

    def _skipped_line(self) -> None:
        skipped, self.skipped = self.skipped, 0
        if skipped:
            self.log.info("... %d line%s skipped (more than %d a minute)", skipped, "" if skipped == 1 else "s",
                          MOST_LINES, extra={"module_output": True})

    def _roll(self) -> None:
        """(locked) A new minute: what was skipped in the last one is said."""
        if clock() - self.window >= WINDOW:
            self._skipped_line()
            self.window, self.count = clock(), 0

    def _at_minute_end(self) -> None:
        with self.lock:
            self.timer = None
            self._roll()

    def take(self) -> bool:
        """Whether one more line may be logged now (cheap: checked before anything is read from the line). A line not
        taken is counted as skipped."""
        with self.lock:
            self._roll()
            if self.count >= MOST_LINES:
                self.skipped += 1
                if self.timer is None:       # (said at the end of the minute even if it prints nothing more)
                    left = max(0.0, WINDOW - (clock() - self.window)) + 0.05
                    self.timer = threading.Timer(left, self._at_minute_end)
                    self.timer.daemon = True
                    self.timer.start()
                return False
            self.count += 1
            return True

    def write(self, level: int, text: str, trace: str = "") -> None:
        """A line already taken (``take``): on one line, cut short, its secrets blanked, into the Logs."""
        if not self.log.isEnabledFor(level):
            return
        text = cut(_clean(self.module_id, one_line(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(text)))))
        record = self.log.makeRecord(self.log.name, level, "(module)", 0, "%s", (text,), None,
                                     extra={"module_output": True})
        if trace:
            from bongo import standins
            record.exc_text = cut_trace(_clean(self.module_id, str(trace).rstrip()))
            standins.clean_record(record)
        self.log.handle(record)

    def emit(self, level: int, text: str, trace: str = "") -> bool:
        """One line it printed or logged (``trace``: a traceback that goes with it). False if it was skipped."""
        if not self.take():
            return False
        self.write(level, text, trace)
        return True

    def flush(self) -> None:
        """Its process has ended: say what was skipped now, not at its next line."""
        with self.lock:
            self._skipped_line()


# -- its status line (bongo/abilities.py ``Store.say``): a line when it changes, not every time it is said -----------------
STATUS_QUIET = 15 * 60   # s between two lines for a status that is fine but worded differently ("checked 2 min ago")
PROBLEM_QUIET = 60       # s between two lines for a problem worded differently


_CODE = re.compile(r"\b(HTTP|status|error|code)(\s*[:#]?\s*)([1-5]\d\d)\b", re.I)


def status_key(text: str) -> str:
    """What counts as the same status: its words with the numbers taken out ("trying again in 3 min" is the same as
    "trying again in 2 min"), but an HTTP status code kept ("HTTP 401" isn't "HTTP 503")."""
    codes = []

    def keep(found):
        codes.append(found.group(0))
        return "\x00"
    key = re.sub(r"\d+(?:[.,:]\d+)*", "#", _CODE.sub(keep, text))
    put_back = iter(codes)
    return re.sub("\x00", lambda _found: next(put_back), key)


STATUS_MOST = 6         # status lines logged for one module every STATUS_WINDOW s at most (a status flapping between
STATUS_WINDOW = 600     # fine and a problem would otherwise be a line every tick); the rest counted and said once


class Statuses:
    """When each module's status line was last logged, and as what."""

    def __init__(self):
        self.lock = threading.Lock()
        self.last: dict = {}      # module id -> (ok, key, when)
        self.allowance = Allowance(STATUS_MOST, STATUS_WINDOW)

    def changed(self, module_id: str, text: str, ok: bool) -> bool:
        """Whether a status just said is worth a line: the first, a problem starting or ending, another problem a
        minute after the last line, or other words for a fine one ``STATUS_QUIET`` after the last line."""
        now, key = clock(), status_key(text)
        with self.lock:
            last = self.last.get(module_id)
            if last is not None:
                was_ok, was_key, at = last
                if was_ok == ok and (was_key == key or now - at < (STATUS_QUIET if ok else PROBLEM_QUIET)):
                    return False
            self.last[module_id] = (ok, key, now)
        return True

    def allowed(self, module_id: str) -> tuple[bool, int]:
        """Whether a changed status may be logged (``Allowance``), and how many changes were left out before it."""
        return self.allowance.take(module_id)

    def forget(self, module_id: str) -> None:
        with self.lock:
            self.last.pop(module_id, None)
