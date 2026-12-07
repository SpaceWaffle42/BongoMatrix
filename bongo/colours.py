"""Colours as settings give them ("#RRGGBB"), and blending two: one copy for every look."""


def rgb(value: str) -> tuple[int, int, int]:
    """``"#RRGGBB"`` (or ``"RRGGBB"``) -> (r, g, b)."""
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def mix(a, b, k: float) -> tuple[int, ...]:
    """Colour ``a`` blended towards ``b`` by ``k`` (0: a, 1: b), rounded."""
    return tuple(round(x + (y - x) * k) for x, y in zip(a, b))
