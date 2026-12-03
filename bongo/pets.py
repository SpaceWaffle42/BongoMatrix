"""The Matrix's pet: one animal and one name, shared by everything that shows it.

    "pet": {"kind": "cat", "name": "Mochi", "coat": "shorthair.ginger_tabby", "collar": "red", "dress_up": true,
            "decor": {"cat": {"bed": "basket", "wallpaper": "dots"}, "hamster": {"post": "none"}}}

The Pet module, the Wander overlay and (soon) the Pet clock all draw this pet; there is no way
to give them different ones. ``kind`` is an art set in resources/pet (``<kind>.json`` beside
``<kind>.webp.b64``), so adding an animal is adding its art. ``coat`` is one of the colourings
listed in ``<kind>.json`` ("shape.colour" ids; left out, the kind's default). The name is drawn in the pet's
tiny 3x5 font (name tag, speech banners), so it keeps to the characters that font has.

``decor`` is what furnishes each animal's own home (the Pet module's Decor card; council 24 Nov: each pet keeps its
own), by kind and then slot: bed, bowl, toy, post, wallpaper, floor, hideout. A slot left out is that animal's own
home's piece; the options each animal has are in ``resources/pet/decor/decor.json`` (decor_options).

The animals are all our own art (tools/build_house_pets.py) and ship with every build.

``collar`` ("" for none) is worn every day; with ``dress_up`` on (the default) she also dresses
for the season: a Santa hat through December to Boxing Day, a bow or heart glasses in the days
before Valentine's and cupid's on the day. Each animal has its own version of each piece. The
``antlers`` piece (the reindeer antlers, the dog's wreath, the bunny's Rudolph nose...) is still in
every animal's art but the calendar never puts it on: on a 64x32 panel the cat's antlers looked like
candles, not antlers, so Christmas is the Santa hat only (Billy, 3 Dec 2026).
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

BUILT_IN = Path(__file__).resolve().parents[1] / "resources" / "pet"
# the dog's breeds, each its own kind (the Pet page shows them under Dog, after Biscuit)
DOGS = ["jackrussell", "spaniel", "dachshund", "corgi", "frenchie", "pug", "shepherd", "cockapoo"]
# the animals in the order the Pet page shows them
ORDER = ["cat", "bunny", "dog", *DOGS, "hamster", "lizard", "flamingo", "sheep", "monster", "alien", "rock"]


def art_file(name: str) -> Path:
    """An art file (``cat.json``, ``places/places.webp.b64``...)."""
    return BUILT_IN / name


def kinds_found() -> list[str]:
    """Every animal with art here, in ORDER."""
    return [k for k in ORDER if (BUILT_IN / f"{k}.json").exists()]


NAME = re.compile(r"[A-Za-z0-9 '.!?-]{1,12}")


@dataclass(frozen=True)
class Pet:
    kind: str = "cat"
    name: str = "Mochi"
    coat: str = ""  # "" = the kind's default coat
    collar: str = ""  # "" = no collar
    dress_up: bool = True  # seasonal outfits
    decor: tuple = ()  # this kind's home furnishings that aren't its own home's: ((slot, option), ...), sorted


@lru_cache(maxsize=len(ORDER) + 16)   # every kind, with room to grow
def _index(kind: str) -> dict:
    try:
        return json.loads(art_file(f"{kind}.json").read_text())
    except (OSError, ValueError):
        return {}


def coats(kind: str) -> list[str]:
    """The coats there is art for, default first (empty if the kind has only one look)."""
    return [c["id"] for c in _index(kind).get("coats", [])]


def coat_names(kind: str) -> list[dict]:
    """[{"id", "name"}] for the kind's coats, default first, for the dashboard."""
    return [{"id": c["id"], "name": c.get("name", c["id"])} for c in _index(kind).get("coats", [])]


def collars(kind: str) -> list[str]:
    """The collar colours there is art for (none for an animal without outfits)."""
    return sorted(o.split("_", 1)[1] for o in _index(kind).get("outfits", {}) if o.startswith("collar_"))


def wearing(pet: "Pet", day: dt.date) -> tuple:
    """What ``pet`` has on today: her collar, and a seasonal outfit if she dresses up."""
    out = [f"collar_{pet.collar}"] if pet.collar else []
    if pet.dress_up:
        if day.month == 12 and day.day <= 26:
            out.append("santa_hat")   # every day: never the antlers (see the module docstring)
        elif day.month == 2 and 10 <= day.day <= 14:
            out.append("cupid" if day.day == 14 else "red_bow" if day.day % 2 == 0 else "heart_glasses")
    return tuple(out)


def default_coat(kind: str) -> str:
    return _index(kind).get("default", "")


def default_name(kind: str) -> str:
    """A new pet's name: the one its art comes with (Biscuit the dog, Krax the monster...)."""
    name = _index(kind).get("name")
    return name if isinstance(name, str) and NAME.fullmatch(name) else Pet.name


GROUPS = {k: "dog" for k in DOGS}                              # the dog's other shapes: the Pet page shows them under Dog


def accessory(kind: str) -> str:
    """What its everyday accessory is ("collar", the bunny's "flower", Pebble's "bow tie"...)."""
    return _index(kind).get("accessory") or "collar"


def title(kind: str) -> str:
    """What the Pet page calls the animal ("Jack Russell")."""
    return _index(kind).get("title") or kind.replace("_", " ").title()


def group(kind: str) -> str:
    """The animal a kind is a shape of (the Pet page: pick the animal, then its shape, then its colour)."""
    return GROUPS.get(kind, kind)


def shape(coat: str) -> str:
    """The shape part of a coat id ("shorthair" of "shorthair.tuxedo")."""
    return coat.split(".", 1)[0] if "." in (coat or "") else ""


def kinds() -> list[str]:
    """The animals there is art for."""
    return kinds_found() or ["cat"]


# The rooms the pet's home can be, by size: what the Pet page's preview offers ("Small / Medium / Large") and the
# place each one is drawn in (bongo/modules/pet/places.py: the house is 64x32; rooms.py: 96x48 and 128x64).
# tests/test_pet_page.py checks these still match the modules' own rooms.
ROOM_SIZES = (
    {"size": "small", "label": "Small", "width": 64, "height": 32, "place": "house"},
    {"size": "medium", "label": "Medium", "width": 96, "height": 48, "place": "living_room"},
    {"size": "large", "label": "Large", "width": 128, "height": 64, "place": "playroom"},
)


def room_sizes(kind: str, panel: tuple[int, int] = (64, 32)) -> list[dict]:
    """The room sizes to offer for this animal on a panel of this size. Today that is all of them for everyone:
    no animal is kept out of a size, and any room can be shown on any panel (a room bigger than the panel is
    followed by the view; a smaller one fills part of it). A limit, if one is ever decided, goes here and nowhere
    else, so the dashboard offers exactly what works."""
    return [dict(r) for r in ROOM_SIZES]


def of(config: dict) -> Pet:
    """The configured pet. Whatever of it is unusable falls back on its own (an unknown coat or collar is
    the kind's default, an unknown kind the cat) and the rest is kept: never a whole new pet."""
    rule = config.get("pet")
    if not isinstance(rule, dict):
        return Pet()
    kind = rule.get("kind", Pet.kind)
    if kind not in kinds():
        kind = Pet.kind
    name = rule.get("name")
    name = name.strip() if isinstance(name, str) and NAME.fullmatch(name.strip()) else default_name(kind)
    coat = rule.get("coat") if rule.get("coat") in coats(kind) else ""
    collar = rule.get("collar") if rule.get("collar") in collars(kind) else ""
    decor = rule.get("decor") if isinstance(rule.get("decor"), dict) else {}
    return Pet(kind=kind, name=name, coat=coat, collar=collar, dress_up=rule.get("dress_up", True) is not False,
               decor=decor_of(kind, decor.get(kind)))


def problems(rule) -> list[str]:
    """Readable problems with the ``pet`` section of the config."""
    if rule is None:
        return []
    if not isinstance(rule, dict) or set(rule) - {"kind", "name", "coat", "collar", "dress_up", "decor", "playdates"}:
        return ["pet: must be an object with kind, name, coat, collar, dress_up, decor and playdates"]
    out = []
    kind = rule.get("kind", Pet.kind)
    if not isinstance(kind, str):   # (a list or object where the name goes: said, never looked up: it can't be a key)
        kind = ""
    if rule.get("kind", Pet.kind) not in kinds():
        out.append(f"pet.kind: one of {', '.join(kinds())}")
    elif rule.get("coat") not in (None, "") and rule.get("coat") not in coats(kind):
        out.append(f"pet.coat: one of the {kind}'s coats")
    if rule.get("collar") not in (None, "") and rule.get("collar") not in collars(kind):
        out.append(f"pet.collar: none, or one of {', '.join(collars(kind)) or 'no colours for this animal'}")
    if "dress_up" in rule and not isinstance(rule["dress_up"], bool):
        out.append("pet.dress_up: true or false")
    name = rule.get("name", Pet.name)
    if not isinstance(name, str) or not NAME.fullmatch(name.strip()):
        out.append("pet.name: 1 to 12 letters, digits, spaces or ' . ! ? -")
    return out + decor_problems(rule.get("decor")) + playdate_problems(rule.get("playdates"))


# -- playdates: other household Matrixes' pets visiting (bongo/playdates.py; the Pet page's Playdates card) ----------
#     "playdates": {"allow": true, "auto_accept": false, "minutes": 30}
# allow: pets from the household's other Matrixes may visit this one; auto_accept: an invite for this Matrix's pet to go
# to another is taken at once (off: the Pet page asks first); minutes: how long a visit here lasts (0: until sent home).
PLAYDATE_DEFAULTS = {"allow": True, "auto_accept": False, "minutes": 30}
PLAYDATE_MINUTES = (15, 30, 60, 0)


def playdate_settings(config: dict) -> dict:
    """The playdate settings, each one that is unusable its default."""
    rule = config.get("pet") if isinstance(config.get("pet"), dict) else {}
    saved = rule.get("playdates") if isinstance(rule.get("playdates"), dict) else {}
    out = dict(PLAYDATE_DEFAULTS)
    for key in ("allow", "auto_accept"):
        if isinstance(saved.get(key), bool):
            out[key] = saved[key]
    if saved.get("minutes") in PLAYDATE_MINUTES and not isinstance(saved.get("minutes"), bool):
        out["minutes"] = saved["minutes"]
    return out


def playdate_problems(rule) -> list[str]:
    if rule is None:
        return []
    if not isinstance(rule, dict) or set(rule) - set(PLAYDATE_DEFAULTS):
        return ["pet.playdates: an object with allow, auto_accept and minutes"]
    out = [f"pet.playdates.{k}: true or false" for k in ("allow", "auto_accept") if k in rule and not isinstance(rule[k], bool)]
    if "minutes" in rule and (isinstance(rule["minutes"], bool) or rule["minutes"] not in PLAYDATE_MINUTES):
        out.append("pet.playdates.minutes: 15, 30, 60, or 0 for until sent home")
    return out


# -- decor: each animal's own home, furnished (the Pet module's Decor card) --------------------------------------
DECOR_SLOTS = ("bed", "bowl", "toy", "post", "wallpaper", "floor", "hideout")
DECOR_RENAMED = {"wall": "wallpaper"}   # (the mock-up's name for it)


@lru_cache(maxsize=1)
def decor_index() -> dict:
    """resources/pet/decor/decor.json, read once (the Pet module's decor.py draws from it too); {} without it."""
    try:
        return json.loads(art_file("decor/decor.json").read_text())
    except (OSError, ValueError):
        return {}


def decor_options(kind: str) -> dict:
    """{slot: [option, ...]} this animal can have (its own home's piece first: its default). A slot it hasn't got
    isn't there (the flamingo has only a water dish)."""
    slots = decor_index().get("kinds", {}).get(kind, {}).get("slots", {})
    return {s: list(slots[s]) for s in DECOR_SLOTS if s in slots}


def decor_default(kind: str) -> dict:
    """Its own home: {slot: option}."""
    return {s: ids[0] for s, ids in decor_options(kind).items()}


def decor_choice(kind: str, decor: tuple | dict = ()) -> dict:
    """Every slot this animal has, as chosen (``decor``: Pet.decor or a saved {slot: option}); what isn't chosen, or
    can't be (an option it doesn't have), is its own home's piece."""
    chosen = dict(decor) if isinstance(decor, (dict, tuple, list)) else {}
    options = decor_options(kind)
    return {s: chosen[s] if chosen.get(s) in ids else ids[0] for s, ids in options.items()}


def decor_of(kind: str, saved) -> tuple:
    """Pet.decor from a saved {slot: option}: only what differs from its own home, sorted (so a pet in its own home
    is the same Pet as one saved with no decor at all). Bad entries are left out, never an error."""
    if not isinstance(saved, dict):
        return ()
    default = decor_default(kind)
    full = decor_choice(kind, {DECOR_RENAMED.get(k, k): v for k, v in saved.items() if isinstance(k, str)})
    return tuple(sorted((s, v) for s, v in full.items() if v != default.get(s)))


def decor_theme(kind: str, theme: str) -> dict:
    """A theme for this animal: each slot it has set to the theme's piece where it has that piece, else its own
    home's (council D5; Classic is its own home)."""
    want = decor_index().get("themes", {}).get(theme, {})
    return {s: want[s] if want.get(s) in ids else ids[0] for s, ids in decor_options(kind).items()}


def decor_problems(decor) -> list[str]:
    """Readable problems with ``pet.decor`` ({kind: {slot: option}}), as a save is checked."""
    if decor is None:
        return []
    if not isinstance(decor, dict):
        return ["pet.decor: an object of animals, each with its slots (bed, bowl, toy...)"]
    out = []
    for kind, slots in decor.items():
        if kind not in kinds():
            out.append(f"pet.decor.{kind}: not an animal here ({', '.join(kinds())})")
        elif not isinstance(slots, dict):
            out.append(f"pet.decor.{kind}: an object of slots, e.g. {{\"bed\": \"basket\"}}")
        else:
            options = decor_options(kind)
            for slot, option in slots.items():
                slot = DECOR_RENAMED.get(slot, slot)   # (an old name: migrate_decor renames it)
                if slot not in options:
                    out.append(f"pet.decor.{kind}.{slot}: the {title(kind).lower()} has "
                               f"{', '.join(options) or 'nothing to furnish'}")
                elif option not in options[slot]:
                    out.append(f"pet.decor.{kind}.{slot}: one of {', '.join(options[slot])}")
    return out


def migrate_decor(config: dict) -> list[str]:
    """At config load: ``pet.decor`` made something a save would take. A slot under its old name ("wall") gets its
    new one, and what can't be used (an animal or slot this Matrix hasn't got, an option that animal hasn't: an
    older or newer Matrix's) is dropped, so that slot is its own home's piece again. Running it again changes
    nothing; missing decor is each pet's own home."""
    rule = config.get("pet")
    if not isinstance(rule, dict) or "decor" not in rule:
        return []
    decor, notes = rule["decor"], []
    if not isinstance(decor, dict):
        config["pet"] = {k: v for k, v in rule.items() if k != "decor"}
        return ["pet.decor: unreadable, so every pet is back in its own home"]
    fixed = {}
    for kind, slots in decor.items():
        if kind not in kinds() or not isinstance(slots, dict):
            notes.append(f"pet.decor.{kind}: dropped ({'no such animal here' if kind not in kinds() else 'not an object of slots'})")
            continue
        options, keep = decor_options(kind), {}
        for slot, option in slots.items():
            new = DECOR_RENAMED.get(slot, slot)
            if new in options and option in options[new]:
                keep[new] = option
            else:
                notes.append(f"pet.decor.{kind}.{slot}: {option!r} dropped (its own home's piece instead)")
        if keep:
            fixed[kind] = keep
    if fixed != decor:
        config["pet"] = {**rule, "decor": fixed} if fixed else {k: v for k, v in rule.items() if k != "decor"}
        notes = notes or ["pet.decor: slot names brought up to date"]
    return notes
