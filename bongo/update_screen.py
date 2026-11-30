"""The panel while an update goes in (bongo/update.py): ``UPDATING...`` with the versions and "Don't unplug", and,
once, ``UPDATE FAILED`` after a new version wouldn't start and the old one came back.

It reads data/update-status.json (and update-staged.json for the version numbers), at most every ``LOOK`` seconds.
The download happens quietly while the Matrix keeps playing; this shows only for the swap and the restart.
A Live overlay like the setup screen, laid out on the frame it is given (already the safe area).
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

from PIL import Image

from bongo import __version__, netname, update
from bongo.setup_screen import BLUE, RED, WARM, WHITE, SetupScreen

LOOK = 2            # s between looks at the update's files
FAILED_SHOWN = 90   # s after a failed update that the panel says so (it is shown once: the old version restarted)
GOING = ("installing", "restarting")


def version_text(word: object) -> str | None:
    return f"v{word}" if isinstance(word, str) and word else None


class UpdateScreen:
    _lines = SetupScreen._lines   # (the same centred, scrolling lines)

    def __init__(self, fonts, data: Path, clock=time.monotonic, wall=lambda: dt.datetime.now(dt.timezone.utc)):
        self.fonts, self.data, self.clock, self.wall = fonts, Path(data), clock, wall
        self._read_at = -1e9
        self._key = None
        self._since = 0.0
        self._lines_now = None
        self.started = wall().replace(microsecond=0)   # (the status file keeps whole seconds) the failure screen is for a failure that happened during this run, once

    def _state(self):
        now = self.clock()
        if now - self._read_at < LOOK:
            return self._lines_now
        self._read_at = now
        self._lines_now = None
        said = update.status(self.data) or {}
        state = said.get("state")
        if state in GOING and update.busy(self.data):
            held = update.staged(self.data) or {}
            if held.get("commit") not in (said.get("target"), said.get("current")):
                held = {}   # (another update's versions)
            before, after = version_text(held.get("from")), version_text(held.get("to"))
            self._lines_now = ("going", before, after)
        elif state == "rolled_back" and isinstance(said.get("failed"), str):   # (a new version that wouldn't start)
            try:
                when = dt.datetime.fromisoformat(said["at"])
                age = (self.wall() - when).total_seconds()
            except (KeyError, TypeError, ValueError):
                when, age = None, FAILED_SHOWN
            if when is not None and 0 <= age < FAILED_SHOWN and when >= self.started:
                self._lines_now = ("failed",)
        return self._lines_now

    def overlay(self, frame: Image.Image) -> Image.Image:
        key = self._state()
        if key is None:
            self._key = None
            return frame
        now = self.clock()
        if key != self._key:
            self._key, self._since = key, now
        w, h = frame.size
        img = Image.new("RGB", (w, h), netname.BG)
        if key[0] == "going":
            lines = [("UPDATING...", WHITE, None)]
            lines.append((f"{key[1]} > {key[2]}", WARM, None) if key[1] and key[2] else ("NEW VERSION", WARM, None))
            lines.append(("Don't unplug", BLUE, None))
        else:
            lines = [("UPDATE FAILED", RED, None), (f"Back on v{__version__}", WHITE, None), ("See Logs", BLUE, None)]
        self._lines(img, 0, w, lines, now - self._since)
        return img
