"""The pet's own home, furnished as chosen (the Decor card; council 24 Nov D1-D5).

resources/pet/decor/ (tools/build_house_pets.py, from the Animator projects in tools/house_pets_src/decor) holds
every decor piece at its spot in the 64x32 home, each home's backdrop, Back and NightSky layers, and each animal's
options. A home is drawn as the build draws the shipped one (compose_home): its backdrop with the wallpaper and
floor chosen, its Back layer, the night sky at night, then the hideout, post, bed and bowl. Its own pieces give
exactly the home in ``<kind>.json``, so a pet in its own home looks as it always has.

Toys and the wheel are still unless she is playing with them (24 Nov): ``frames`` gives a toy's frames,
frame 0 the one it rests in; the styles only move on from it while the toy moves."""
from __future__ import annotations

import base64
import io
from functools import lru_cache

from PIL import Image

from bongo.pets import art_file, decor_choice
from bongo.pets import decor_index as index

# index(): decor.json, read once for the pet (bongo/pets.py) and its home here
HOME_SLOTS = ("hideout", "post", "bed", "bowl")   # the order the home's own layers are drawn in


@lru_cache(maxsize=1)
def _atlas() -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(art_file("decor/decor.webp.b64").read_text()))).convert("RGBA")


def _layer(rect) -> Image.Image:
    """An atlas rectangle [x, y, w, h, room x, room y] on a clear 64x32 layer."""
    x, y, w, h, rx, ry = rect
    out = Image.new("RGBA", (64, 32))
    out.alpha_composite(_atlas().crop((x, y, x + w, y + h)), (rx, ry))
    return out


def available() -> bool:
    return bool(index()) and art_file("decor/decor.webp.b64").exists()


def home_of(kind: str) -> str | None:
    return index().get("kinds", {}).get(kind, {}).get("home")


@lru_cache(maxsize=48)
def rooms(kind: str, decor: tuple) -> tuple[Image.Image, Image.Image, Image.Image]:
    """(day, bowl empty, night base) RGB for ``kind``'s home furnished as ``decor`` (Pet.decor: what differs from
    its own home). The night base is lit by art.lit_night as the shipped one is."""
    choice = decor_choice(kind, decor)
    home = index()["homes"][home_of(kind)]
    options = index()["options"]

    def flat(frame: int, night: bool = False) -> Image.Image:
        img = Image.new("RGBA", (64, 32), (0, 0, 0, 255))
        img.alpha_composite(_layer(home["backdrop"]))
        for slot in ("wallpaper", "floor"):
            if choice.get(slot, "home") != "home":
                img.alpha_composite(_layer(options[slot][choice[slot]]["frames"][0]))
        if "back" in home:
            img.alpha_composite(_layer(home["back"]))
        if night and "nightsky" in home:
            img.alpha_composite(_layer(home["nightsky"]))
        for slot in HOME_SLOTS:
            if choice.get(slot, "none") != "none":
                frames = options[slot][choice[slot]]["frames"]
                img.alpha_composite(_layer(frames[min(frame, len(frames) - 1)] if slot == "bowl" else frames[0]))
        return img.convert("RGB")
    return flat(0), flat(1), flat(0, True)


def travelling(decor: tuple) -> tuple:
    """What she takes to the eight places (council 30 Nov, D2): her chosen bed, bowl and toy. The post, hideout,
    wallpaper and floor stay at home."""
    keep = set(index().get("travel", ("bed", "bowl", "toy")))
    return tuple((s, v) for s, v in decor if s in keep)


def _place_choice(kind: str, decor: tuple) -> dict:
    """The bed and bowl she brings to a place: only one chosen on the Decor card (her own home's stays at home, and
    the place keeps its own: a pet with no decor sees every place as it always was)."""
    chosen = dict(travelling(decor))
    full = decor_choice(kind, decor)
    return {s: full[s] for s in ("bed", "bowl") if s in chosen and s in full}


@lru_cache(maxsize=64)
def place_rooms(place: str, kind: str, decor: tuple) -> tuple[Image.Image, Image.Image, Image.Image]:
    """(day, bowl empty, night base) RGB for one of the eight places with the bed and bowl she has chosen standing
    where the place's own are (every place has the front-floor layout: the same spots as her home). The place's
    own layers are drawn as the build draws them: backdrop, night sky, its pieces, bed, bowl."""
    mine = _place_choice(kind, decor)
    layers = index()["places"][place]["layers"]
    options = index()["options"]

    def flat(frame: int, night: bool = False) -> Image.Image:
        img = Image.new("RGBA", (64, 32), (0, 0, 0, 255))
        order = ["backdrop", *(["nightsky"] if night else []), "pieces", "bed", "bowl"]
        for layer in order:
            if layer in mine and mine[layer] != "none":
                frames = options[layer][mine[layer]]["frames"]
                img.alpha_composite(_layer(frames[min(frame, len(frames) - 1)] if layer == "bowl" else frames[0]))
            elif layer not in mine and layers.get(layer):
                rects = layers[layer]
                img.alpha_composite(_layer(rects[min(frame, len(rects) - 1)]))
        return img.convert("RGB")
    return flat(0), flat(1), flat(0, True)


def place_pieces(place: str, kind: str, decor: tuple) -> dict:
    """The place's floor pieces ("pieces" of places.json) with her chosen bed and bowl in place of its own."""
    mine = _place_choice(kind, decor)
    out = dict(index()["places"][place]["pieces"])
    for slot, option in mine.items():
        entry = index()["options"][slot].get(option, {}).get("piece")
        if entry:
            out[slot] = entry
        else:
            out.pop(slot, None)
    return out


def pieces(kind: str, decor: tuple) -> dict:
    """What stands on the furnished home's floor, as ``<kind>.json``'s "pieces" (name -> [x, y, w, h, depth key,
    mask rows]): the chosen hideout, post, bed and bowl, each with its depth key, so she walks behind and in front
    of them and shrinks with depth as she does in her own home."""
    choice = decor_choice(kind, decor)
    options = index()["options"]
    return {slot: options[slot][choice[slot]]["piece"] for slot in HOME_SLOTS
            if choice.get(slot, "none") != "none" and "piece" in options[slot][choice[slot]]}


@lru_cache(maxsize=16)
def frames(toy: str) -> tuple:
    """A toy's frames as ((picture, dx, dy), ...): frame 0 cropped to what's drawn (the picture it rests as), every
    other frame placed by (dx, dy) from frame 0's top left, so it rolls or wiggles in place. () for no such toy."""
    o = index().get("options", {}).get("toy", {}).get(toy)
    if not o:
        return ()
    imgs = [_layer(r) for r in o["frames"]]
    b0 = imgs[0].getbbox()
    out = []
    for img in imgs:
        b = img.getbbox() or b0
        out.append((img.crop(b), b[0] - b0[0], b[1] - b0[1]))
    return tuple(out)


def mode(toy: str) -> str:
    """How a toy moves while she plays with it: "roll" (the ball, the yarn) or "wiggle"."""
    return index().get("options", {}).get("toy", {}).get(toy, {}).get("mode", "wiggle")


def toy_of(kind: str, decor: tuple) -> str | None:
    """The toy chosen for her toy home (None: she has no toy slot, and keeps her own ball)."""
    return decor_choice(kind, decor).get("toy")


def tile(slot: str, option: str, kind: str = "cat") -> Image.Image:
    """The Decor card's picture of one option (RGB, on the panel's black): a piece trimmed with a little room
    round it; a wallpaper or floor as the whole back wall or floor of ``kind``'s home with it."""
    if slot in ("wallpaper", "floor"):
        img = Image.new("RGBA", (64, 32), (0, 0, 0, 255))
        img.alpha_composite(_layer(index()["homes"][home_of(kind)]["backdrop"]))
        if option != "home":
            img.alpha_composite(_layer(index()["options"][slot][option]["frames"][0]))
        rows = index().get("wall_rows", 13)
        return img.convert("RGB").crop((0, 0, 64, rows) if slot == "wallpaper" else (0, rows, 64, 32))
    o = index()["options"][slot][option]
    img = _layer(o["frames"][0])
    box = img.getbbox()
    pad = 2
    out = Image.new("RGB", (box[2] - box[0] + 2 * pad, box[3] - box[1] + 2 * pad), (27, 29, 36))
    out.paste(img.crop(box), (pad, pad), img.crop(box))
    return out
