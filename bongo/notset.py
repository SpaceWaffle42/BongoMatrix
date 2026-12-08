"""The "time not set" screen: what the panel shows in place of a screen that needs the time and can't show "--:--"
itself (``Style.needs_clock``: the word clocks, Binary, Minimal), while the Matrix's clock isn't set
(bongo/timesync.py). Council 8 Dec 2026 (W2 D, option C).

"--:--" built from the logo's blocks (3 x 3, a darker middle, 1 px apart) in the Big clock's amber, the colon
blinking; under it the lines of notices.PANEL_LINES["time_not_set"] take turns, in tom-thumb through the setup screen's
lines. The blocks shrink (3 a dash, then 2, then 1) before the words would have to go; where the words don't fit below, they go.
"""
from __future__ import annotations

from PIL import Image, ImageDraw

from bongo import netname, notices
from bongo.setup_screen import SetupScreen

AMBER = (255, 181, 71)
SECONDS = 3.0      # each line of words
WORDS_H = 9        # rows a line of words takes


class NotSet:
    _lines = SetupScreen._lines

    def __init__(self, fonts):
        self.fonts = fonts

    def frame(self, w: int, h: int, t: float) -> Image.Image:
        img = Image.new("RGB", (w, h), netname.BG)   # one background, the words' band included
        d = ImageDraw.Draw(img)
        darker = tuple(c * 2 // 3 for c in AMBER)

        def block(x, y):
            d.rectangle([x, y, x + 2, y + 2], fill=AMBER)
            d.point((x + 1, y + 1), fill=darker)

        for dash in (3, 2, 1):                       # blocks a dash: the most that fit
            dw = dash * 4 - 1
            width = 4 * dw + 3 + 3 + 3 + 3 + 3        # dash gap dash, space colon space, dash gap dash
            if width <= w - 2:
                break
        words = h >= 3 + 3 + WORDS_H + 2
        top = (h - (3 + 3 + WORDS_H)) // 2 if words else (h - 3) // 2
        x = (w - width) // 2
        for k in range(4):
            for b in range(dash):
                block(x + b * 4, top)
            x += dw + 3
            if k == 1:
                if int(t * 2) % 2 == 0:              # the colon: one block, blinking
                    block(x, top)
                x += 6
        if words:
            words = notices.PANEL_LINES["time_not_set"]
            text, colour = words[int(t // SECONDS) % len(words)]
            box = Image.new("RGB", (w, WORDS_H), netname.BG)
            self._lines(box, 0, w, [(text, colour, None)], t % SECONDS)
            img.paste(box, (0, top + 3 + 3))
        return img
