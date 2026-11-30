"""Settings > Device > Colour order: a red, a green and a blue bar on the panel while the box is open, so a panel
that swaps colours shows it at once (the order is picked in ``panel.rgb_sequence``)."""
from __future__ import annotations

import time

from PIL import Image, ImageDraw

SEQUENCES = ("RGB", "RBG", "GRB", "GBR", "BRG", "BGR")   # the orders the LED driver knows (its led_rgb_sequence)
KEEPS = 90   # s the pattern stays up with no sign from the open page (it asks again every 30 s): never left on by a closed tab


class ColourTest:
    def __init__(self, clock=time.monotonic):
        self.clock, self.until = clock, 0.0

    @property
    def on(self) -> bool:
        return self.clock() < self.until

    def start(self) -> None:
        self.until = self.clock() + KEEPS

    def stop(self) -> None:
        self.until = 0.0

    def overlay(self, frame: Image.Image) -> Image.Image:
        """A live overlay (bongo/live.py): the whole panel, three bars, left to right red, green, blue."""
        if not self.on:
            return frame
        out = Image.new("RGB", frame.size, (0, 0, 0))
        draw, w, h = ImageDraw.Draw(out), frame.width, frame.height
        for i, (colour, letter) in enumerate((((255, 0, 0), "R"), ((0, 255, 0), "G"), ((0, 0, 255), "B"))):
            left, right = w * i // 3, w * (i + 1) // 3 - 1
            draw.rectangle([left, 0, right, h - 1], fill=colour)
            draw.text(((left + right) // 2 - 2, h // 2 - 5), letter, fill=(0, 0, 0) if i == 1 else (255, 255, 255))
        return out
