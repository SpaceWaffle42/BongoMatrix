"""Analogue: a round dial with the day and date beside it, and a minimal wide face whose
seconds fill a ring of dots. Drawn at 4x and scaled down, for smooth hands."""
from __future__ import annotations

import math

from PIL import Image, ImageDraw

from bongo.colours import rgb
from bongo.module import Style

from .common import date_text, scaled, thick

W, H, S = 64, 32, 4


def _hand(d, cx, cy, frac, length, width, colour, sx=1.0):
    a = frac * 2 * math.pi
    d.line([cx, cy, cx + length * math.sin(a) * sx, cy - length * math.cos(a)], fill=colour, width=width)


class Dial(Style):
    """Dial: a round face with ticks and a sweeping second hand, the day and date beside it."""
    group = "Analogue"
    fps = 20
    defaults = {"second_hand": True, "background": "#000000", "face_colour": "#464650", "tick_colour": "#C8C8D2",
                "hand_colour": "#F0F0F0", "second_colour": "#FF4632", "accent": "#FFB547", "text_colour": "#EBEBEB",
                "month_colour": "#AFAFB9"}

    def render(self, now):
        c = {k: rgb(v) for k, v in self.settings.items() if isinstance(v, str) and v.startswith("#")}
        w, h = self.ctx.width, self.ctx.height
        size = min(H, h, w)                                  # the face is a square as tall as the safe area allows
        cx, cy, r = 64, 64, 54
        key = (c["background"], c["face_colour"], c["tick_colour"])
        kept = getattr(self, "_face", None)
        if kept is None or kept[0] != key:             # (the ring and ticks don't change between frames: drawn once)
            face = Image.new("RGB", (H * S, H * S), c["background"])
            fd = ImageDraw.Draw(face)
            fd.ellipse([cx - r, cy - r, cx + r, cy + r], outline=c["face_colour"], width=4)
            for k in range(12):
                a = k / 12 * 2 * math.pi
                ln = 12 if k % 3 == 0 else 6
                fd.line([cx + (r - 4) * math.sin(a), cy - (r - 4) * math.cos(a),
                         cx + (r - 4 - ln) * math.sin(a), cy - (r - 4 - ln) * math.cos(a)],
                        fill=c["tick_colour"], width=4 if k % 3 == 0 else 3)
            kept = self._face = (key, face)
        img = kept[1].copy()
        d = ImageDraw.Draw(img)
        known = self.ctx.time_known()
        sec = now.second + now.microsecond / 1e6
        mins = now.minute + sec / 60
        hrs = now.hour % 12 + mins / 60
        if known:   # (not set yet: no hands, "--:--" across the face instead)
            _hand(d, cx, cy, hrs / 12, 30, 7, c["hand_colour"])
            _hand(d, cx, cy, mins / 60, 46, 5, c["hand_colour"])
        out = Image.new("RGB", (w, h), c["background"])
        top = (h - size) // 2
        out.paste(img.resize((size, size), Image.LANCZOS), (0, top))
        if not known:
            _unset(out, top, size, c["hand_colour"], c["background"])
        elif self.settings["second_hand"]:                    # drawn sharp at panel size, so it never smears
            a = now.second / 60 * 2 * math.pi                # it ticks, once a second
            od = ImageDraw.Draw(out)
            mid, reach = size // 2, round(12 * size / H)
            od.line([mid, top + mid, round(mid + reach * math.sin(a)), round(top + mid - reach * math.cos(a))],
                    fill=c["second_colour"])
            od.rectangle([mid - 1, top + mid - 1, mid, top + mid],
                         fill=tuple(min(255, v + 10) for v in c["second_colour"]))   # its pivot
        # the day, date and month beside it: one font (6x10: baselines 9, 19, 29 on a full panel), the
        # 3x5 one where that is too wide, and the month given up before the lines would touch
        texts = [(date_text(now, "%a", known=known).upper(), c["accent"]), (date_text(now, "%d", known=known), c["text_colour"]),
                 (date_text(now, "%b", known=known).upper(), c["month_colour"])]
        font = next((f for f in (self.ctx.fonts("6x10"), self.ctx.fonts("tom-thumb"))
                     if size + 1 + f.width("WED") <= w), None)
        if font is not None:
            texts = texts if h >= 3 * font.cap + 2 else texts[:2]
            pitch = min(10, (h - font.cap) // (len(texts) - 1))
            first = max(font.cap, (h - (len(texts) - 1) * pitch - font.cap - 1) // 2 + font.cap)
            x = size + min(6, w - size - font.width("WED"))
            for i, (text, colour) in enumerate(texts):
                thick(font, not known).draw(out, x, first + i * pitch, text, colour)
        return out


def _unset(out: Image.Image, top: int, size: int, colour, background) -> None:
    """"--:--" across the face, in the hands' colour, while the time isn't set: 2 px dashes (3 wide, 1 apart) and a
    colon, at least one dark pixel clear of the ring and the ticks, diagonally too (on the rows nearest the middle where it fits:
    just below the 3 and 9 o'clock ticks on a small face); just "--" where even that won't fit."""
    def lit(x, y):
        return max(abs(a - b) for a, b in zip(out.getpixel((x, y)), background)) > 24

    d = ImageDraw.Draw(out)
    for parts in ((0, 4, None, 10, 14), (0, 4)):                       # x of each dash (None: the colon)
        width = max(p for p in parts if p is not None) + 3
        for dy in (0, 1, -1, 2, -2):
            y = top + size // 2 + dy                                    # the dashes' top row
            if not (top <= y - 2 and y + 3 < top + size):
                continue
            on = lambda x: any(lit(x, yy) for yy in range(y - 1, y + 3))   # noqa: E731 (diagonals too)
            left = next((x for x in range(size // 2, -1, -1) if on(x)), -1) + 2    # (a dark pixel, then the dashes)
            right = next((x for x in range(size // 2, size) if on(x)), size) - 2
            if width <= right - left + 1:
                x0 = left + (right - left + 1 - width) // 2
                for p in parts:
                    if p is None:
                        d.point((x0 + 8, y - 2), fill=colour)
                        d.point((x0 + 8, y + 3), fill=colour)
                    else:
                        d.rectangle([x0 + p, y, x0 + p + 2, y + 1], fill=colour)
                return


class Minimal(Style):
    """Minimal: hands on a wide face; the seconds fill a ring of dots."""
    group = "Analogue"
    needs_clock = True   # (hands and nothing else: the core's "time not set" screen while the clock isn't set)
    fps = 10
    defaults = {"background": "#000000", "hour_hand_colour": "#FFB547", "minute_hand_colour": "#F0F0F0",
                "centre_colour": "#FF503C", "second_colour": "#FF783C", "seconds_gone_colour": "#C85F32",
                "dot_colour": "#5A5A64"}

    def render(self, now):
        c = {k: rgb(v) for k, v in self.settings.items() if isinstance(v, str) and v.startswith("#")}
        w, h = self.ctx.width, self.ctx.height
        img = Image.new("RGB", (w * S, h * S), c["background"])
        d = ImageDraw.Draw(img)
        # drawn to fit the whole canvas (a full panel: an ellipse 110 x 50 about 128, 64 at 4x), so a
        # safe area or a bigger panel keeps the ring and hands inside it and the background everywhere
        cx, cy = w * S // 2, h * S // 2
        rx, ry = round(w * S / 2 * 110 / 128), round(h * S / 2 * 50 / 64)
        k = min(w / W, h / H)                                # how much thicker (or thinner) than on a full panel
        thick = lambda px: max(S - 1, round(px * k))         # (never under a pixel)
        dots = []                                            # the ring, set later on whole LEDs (no smeared dashes)
        for n in range(60):
            a = n / 60 * 2 * math.pi
            dots.append((min(w - 1, max(0, round((cx + rx * math.sin(a)) / S - 0.5))),
                         min(h - 1, max(0, round((cy - ry * math.cos(a)) / S - 0.5)))))
        sec = now.second + now.microsecond / 1e6
        mins = now.minute + sec / 60
        hrs = now.hour % 12 + mins / 60
        _hand(d, cx, cy, hrs / 12, 26 * ry / 50, thick(9), c["hour_hand_colour"], rx / ry)
        _hand(d, cx, cy, mins / 60, 42 * ry / 50, thick(5), c["minute_hand_colour"], rx / ry)
        r = thick(5)
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=c["centre_colour"])
        out = img.resize((w, h), Image.LANCZOS)
        for n, (x, y) in enumerate(dots):
            if n <= now.second:
                out.putpixel((x, y), c["second_colour"] if n == now.second else c["seconds_gone_colour"])
            elif n % 5 == 0:
                out.putpixel((x, y), c["dot_colour"])
        return scaled(out, w, h, c["background"])
