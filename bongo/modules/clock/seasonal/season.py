"""Where a day falls in the year, and the colour helpers every Seasonal scene draws with.

Season time ``f`` runs from 0 to 1 starting on the first day of spring: 1 March in the Northern hemisphere,
1 September in the Southern. Plants and wildlife follow season time (so they flip with the hemisphere); anything
tied to the calendar (festive lights, office days) follows the date itself.
"""
from __future__ import annotations

import datetime as dt

from bongo import colours

from ..common import unit

__all__ = ["SPRING_STARTS", "season_time", "season_name", "mix", "dim", "ramp", "tones", "unit"]

SPRING_STARTS = {"north": (3, 1), "south": (9, 1)}


def season_time(day: dt.date, hemisphere: str) -> float:
    """0 on the first day of spring, 0.25 summer, 0.5 autumn, 0.75 winter, back to 0 a year later."""
    month, first = SPRING_STARTS.get(hemisphere, SPRING_STARTS["north"])
    start = dt.date(day.year, month, first)
    if day < start:
        start = dt.date(day.year - 1, month, first)
    return ((day - start).days % 365) / 365


def season_name(f: float) -> str:
    return ("spring", "summer", "autumn", "winter")[min(3, int(f * 4))]


def mix(a, b, k: float):
    """``colours.mix`` of the first three channels, with ``k`` held to 0..1."""
    return colours.mix(a[:3], b[:3], 0.0 if k < 0 else 1.0 if k > 1 else k)


def dim(c, k: float):
    return tuple(max(0, min(255, round(v * k))) for v in c)


def ramp(*tones) -> tuple:
    return tuple(colours.rgb(c) for c in tones)   # tone 1 (lit) to tone 4 (in shadow)


def tones(drawn) -> dict:
    """{colour: tone 1..4} for the colours a layer was drawn in: lightest first, in up to four bands."""
    ranked = sorted(set(drawn), key=lambda c: -(0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]))
    n = len(ranked)
    return {c: 1 + (k * 4 // n if n > 1 else 1) for k, c in enumerate(ranked)}
