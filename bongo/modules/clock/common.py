"""Shared bits of the Clock styles: the time as text, glow, and the 12/24-hour setting.

While the Matrix's clock isn't set (bongo/timesync.py, ``ctx.time_known()``), ``hm``, ``digits`` and ``date_text``
give dashes, and ``thick`` draws each dash 2 px tall (a font's 1 px dash is lost on LEDs and in the lava's wax)."""
from __future__ import annotations

import datetime as dt
import functools
import hashlib
import re

import numpy as np
from PIL import Image, ImageFilter

HOURS = ["24", "12"]  # "12": 12-hour time without a leading zero (9:41, not 09:41)


def hm(now: dt.datetime, hours: str, seconds: bool = False, known: bool = True) -> str:
    """"17:05" or "5:05" (12-hour), with ":SS" when ``seconds``; "--:--" while the time isn't ``known``."""
    if not known:
        return "--:--" + (":--" if seconds else "")
    h = now.hour if hours == "24" else (now.hour % 12 or 12)
    text = f"{h:02d}:{now.minute:02d}" if hours == "24" else f"{h}:{now.minute:02d}"
    return text + (f":{now.second:02d}" if seconds else "")


def digits(now: dt.datetime, hours: str, seconds: bool = False, known: bool = True) -> str:
    """The time as digits only, always two per field: "1705" / "170542" (12-hour keeps "0505"); dashes while the
    time isn't ``known``."""
    if not known:
        return "-" * (6 if seconds else 4)
    h = now.hour if hours == "24" else (now.hour % 12 or 12)
    return f"{h:02d}{now.minute:02d}" + (f"{now.second:02d}" if seconds else "")


WIDE = {"a": 3, "b": 3, "h": 3, "Y": 4, "j": 3, "A": 3, "B": 3}   # (dashes for a strftime field: most take 2)


def date_text(now: dt.datetime, pattern: str, fallback: str = "%d %b", known: bool = True) -> str:
    """``now`` written with a strftime ``pattern`` taken from the settings. A NUL is dropped (some Pythons refuse it);
    a pattern the system's strftime still can't use gives ``fallback`` instead of breaking the screen. While the
    time isn't ``known``, each field is dashes ("--- -- ---")."""
    if not known:
        return re.sub(r"%-?([a-zA-Z%])", lambda m: "%" if m[1] == "%" else "-" * WIDE.get(m[1], 2), str(pattern).replace("\0", ""))
    try:
        return now.strftime(str(pattern).replace("\0", ""))
    except (ValueError, UnicodeError, OverflowError):
        return now.strftime(fallback)


def colon_on(now: dt.datetime) -> bool:
    return now.microsecond < 500_000


def glow(img: Image.Image, radius: float = 2, strength: float = 1.0) -> Image.Image:
    """Light bleeding around bright pixels, as an LED or a tube would."""
    blur = img.filter(ImageFilter.GaussianBlur(radius))
    out = np.asarray(img, float) + np.asarray(blur, float) * strength
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


class Thick:
    """``font`` with each "-" drawn 2 px tall (one row more, under it): the time not set yet."""

    def __init__(self, font):
        self.font = font

    def __getattr__(self, name):
        return getattr(self.font, name)

    def draw(self, img, x, baseline, text, fill, outline=None):
        advance = self.font.draw(img, x, baseline, text, fill, outline)
        if "-" in text:
            spots, cx = [], x
            for ch in text:
                if ch == "-":
                    spots.append(cx)
                cx += self.font.width(ch)
            if outline is not None:   # the second row's edge first, then every dash row over any edge
                for cx in spots:
                    self.font.draw(img, cx, baseline + 1, "-", fill, outline)
            for cx in spots:
                for dy in ((0, 1) if outline is not None else (1,)):
                    self.font.draw(img, cx, baseline + dy, "-", fill)
        return advance


def thick(font, on: bool = True):
    """``font``, or (``on``) the same font with 2 px dashes (``Thick``)."""
    return Thick(font) if on and not isinstance(font, Thick) else font


def unit(*parts) -> float:
    """A repeatable number in [0, 1) from ``parts`` (the same on every Matrix, after every restart)."""
    return int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big") / 2 ** 64


def tall(font, ch: str, height_scale: int = 2) -> Image.Image:
    """A glyph as an L image trimmed to its ink and stretched ``height_scale`` times taller, for
    the tall narrow digits of flip cards and nixie tubes (crisp: whole rows repeat)."""
    m = Image.new("L", (font.width(ch) + 4, 40))
    font.draw(m, 2, 30, ch, 255)
    box = m.getbbox()
    if box is None:
        return Image.new("L", (1, 1))
    g = m.crop(box)
    return g.resize((g.width, g.height * height_scale), Image.NEAREST)


@functools.lru_cache(maxsize=128)
def ink_box(font, text: str):
    """(left, top, right, bottom) of ``text`` drawn at x 0 on baseline 30 (bottom exclusive)."""
    m = Image.new("L", (font.width(text) + 4, 40))
    font.draw(m, 0, 30, text, 255)
    return m.getbbox() or (0, 30, 0, 30)


def scaled(img: Image.Image, width: int, height: int, background=(0, 0, 0)) -> Image.Image:
    """Styles draw on 64 x 32; a different canvas gets the drawing centred (or cropped) on it, on the
    style's ``background`` so the edges match the middle."""
    if img.size == (width, height):
        return img
    out = Image.new("RGB", (width, height), background)
    out.paste(img, ((width - img.width) // 2, (height - img.height) // 2))
    return out
