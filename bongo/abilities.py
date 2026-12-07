"""What an imported module may ask for beyond drawing its screens (docs/MODULES.md, "Background modules,
controls and the home network"). A module asks in its ``bongo-module.json``:

    "abilities": {
      "background": true,
      "stay": true,
      "controls": ["status", "sleep", "brightness", "playback", "message"],
      "home_address": {"label": "Server address", "ports": [1883, 8883]},
      "settings": {"fields": [{"name": "password", "type": "text", "label": "Password"}], "note": "..."},
      "page": {"file": "page.html", "title": "Drawing wall"},
      "address": true,
      "hardware": {"readings": ["temperature"], "buttons": [{"name": "swap", "label": "Swap button"}],
                   "gpio_in": [{"name": "door", "label": "Door switch", "pull": "up", "edges": "both"}],
                   "i2c": [{"name": "co2", "label": "CO2 sensor (SCD40)", "addresses": ["0x62"]}]}
    }

Nothing here knows what any module is for. This file checks what was asked (``check``: a name it doesn't know
is refused, never skipped), says each ability in plain words for the import review (``words``), and keeps a
module's own settings (``Store``): one set for the whole module, edited in a card of its own in Settings, in a
file only the Matrix's user can read (``Store.file``, written with bongo/private.py). One of them is a secret
when the module names it in ``Module.secrets``, like any other secret setting: its value is then kept where
every module's secrets are (bongo/private.py: ``keep``, ``saved``, ``forget``), never in that file, and never
sent to a browser. A module with no "abilities" gets none of this and runs exactly as before.

"page" and "address" (module API 3): a page of the module's own on the dashboard, shown kept apart in a frame to paired
browsers only and talking only to this module's background task (bongo/pages.py, docs/MODULES.md, "A page on the
dashboard"); and the Matrix's web address (like kitchen.local), given to its background task (``Panel.address``).

"hardware" (module API 4; hardware-scoping.md, sections 5 and 6) is experimental, untested on real hardware, and
does nothing while Settings > Device > Hardware is off. Here it is only checked, said for the review and given its
assignment fields: each button, input and I2C device the module names gets a field of the Matrix's own on its card
(``hardware.<name>``: the pin or the address the owner picks), never given to the module's code, and each pin and
address belongs to one module at a time. Raw access ("gpio_in", "i2c") needs a second tick at install (``review``).
Only the pure ``bongo.hardware.rules`` is used, and only inside the functions that need it.
"""
from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
import threading
import time
import types
from pathlib import Path

KNOWN = ("background", "stay", "controls", "home_address", "settings", "page", "address", "hardware")
CONTROLS = ("status", "sleep", "brightness", "playback", "message")    # (bongo/controls.py does them)
TYPES = ("text", "bool", "int", "number", "choice")   # a field of a module's settings card, as its manifest says it
#                                                       (a "text" one named in Module.secrets is a "secret": ``mark_secrets``)
NAME = re.compile(r"[a-z][a-z0-9_]{0,23}\Z")
RESERVED = ("address", "port")   # the home-network address's own two fields
MOST_FIELDS, MOST_PORTS, MOST_ROWS = 12, 4, 8
MAX_LABEL, MAX_NOTE, MAX_TEXT, LONGEST_TEXT, MAX_STATUS = 30, 400, 100, 200, 80
# "page" and "address" (module API 3; bongo/pages.py): a page of its own on the dashboard, and the Matrix's web address
PAGE_API = 3
PAGE_FILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\.html\Z")   # a file at the top of the module's folder, never a path
MAX_PAGE_TITLE = 30
# A page runs in the owner's browser, where it can reach the internet (a browser can't fully stop it: WebRTC, which
# Chromium lets through whatever the CSP says, and a page navigating its own frame), so anything its module knows
# could leave that way. Hence a second tick at install, and a module with a page may keep no secrets and have no way
# into the home network or the hardware (bongo/pages.py).
PAGE_TICK = ("Let its page run in my browser. It can reach the internet from there, so anything this module knows "
             "could leave that way.")
PAGE_EXCLUDES = {"home_address": "a home-network address", "hardware": "hardware"}
# "hardware" (module API 4): what a module may name, and how many of each
HARDWARE_API = 4
READING_WORDS = {"temperature": "temperature", "humidity": "humidity", "pressure": "air pressure", "light": "light level"}
MOST_DEVICES = 4                    # buttons; and "gpio_in" inputs and "i2c" devices together (MOST_RAW)
MOST_RAW = 4                        # "gpio_in" + "i2c" together: direct access (hardware-scoping.md, section 6)
MOST_ADDRESSES = 8                  # addresses an I2C device may be at (the owner picks one)
PULLS, EDGES = ("up", "down", "none"), ("both", "rising", "falling")
HW = "hardware."                    # the assignment fields' names: "hardware.door" (never a name a module can give a field)
RAW = ("gpio_in", "i2c")            # raw access: the second tick
EXPERIMENTAL = "Experimental, untested on real hardware"
RAW_TICK = ("Let it talk to these devices directly (experimental, untested on real hardware). "
            "Its changes to them can outlast removing it.")     # whenever it asks for any I2C device
INPUTS_TICK = "Let it watch these inputs directly (experimental, untested on real hardware)."   # "gpio_in" only
HARDWARE_OFF = "Hardware is off on this Matrix"
HOST = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\.?\Z")


class Problem(ValueError):
    """What's wrong with a module's "abilities", or with a value typed into its settings: said as it is."""


class Newer(Problem):
    """The module was made for a newer Matrix than this one."""


def _text(value, most: int, what: str, needed: bool = True) -> str:
    if value is None and not needed:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > most or not value.strip().isprintable():
        raise Problem(f"{what} must be some text (up to {most} characters)")
    return value.strip()


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# -- what a module asks for (its bongo-module.json) --------------------------------------------------------
def check(data, api=None) -> dict:
    """A manifest's "abilities" (and its "api"), checked and tidied. {}: it asks for none. Raises ``Problem``."""
    from bongo.module import API   # the module API this Matrix has: 2 added everything in this file

    if api is not None:
        if not isinstance(api, int) or isinstance(api, bool) or api < 1:
            raise Problem(f'"api" must be a whole number (the module API it needs: 2 for abilities, {PAGE_API} for a page, '
                          f'pop-ups and private looks, {HARDWARE_API} for hardware)')
        if api > API:
            raise Newer(f"it needs a newer Matrix than this one (it was made for module API {api}; this Matrix has {API}). "
                          "Update the Matrix in Settings > Software, then import it again")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Problem('"abilities" must be an object')
    for key in data:
        if key not in KNOWN:
            raise Problem(f'"abilities": this Matrix doesn\'t know "{str(key)[:40]}" (it knows {", ".join(KNOWN)}). '
                          "If the name is right, the module needs a newer Matrix: update it in Settings > Software")
    out = {}
    if "background" in data:
        if data["background"] is not True:
            raise Problem('"abilities": "background" is true, or left out')
        out["background"] = True
    if "stay" in data:                       # its screens may keep the panel while something is live (Style.stay)
        if data["stay"] is not True:
            raise Problem('"abilities": "stay" is true, or left out')
        out["stay"] = True
    if "controls" in data:
        wanted = data["controls"]
        if not isinstance(wanted, list) or not wanted or len(set(map(str, wanted))) != len(wanted):
            raise Problem(f'"abilities": "controls" is a list of {", ".join(CONTROLS)} (each once)')
        for name in wanted:
            if name not in CONTROLS:
                raise Problem(f'"abilities": this Matrix has no control called "{str(name)[:40]}" (it has {", ".join(CONTROLS)}). '
                              "If the name is right, the module needs a newer Matrix: update it in Settings > Software")
        if not out.get("background"):
            raise Problem('"abilities": "controls" need "background": true (they are used from its background task)')
        out["controls"] = [c for c in CONTROLS if c in wanted]
    if "home_address" in data:
        home = data["home_address"]
        if not isinstance(home, dict) or set(home) - {"label", "ports"}:
            raise Problem('"abilities": "home_address" is {"ports": [1883], "label": "Server address"}')
        ports = home.get("ports")
        if (not isinstance(ports, list) or not 1 <= len(ports) <= MOST_PORTS or len(set(map(str, ports))) != len(ports)
                or not all(isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 65535 for p in ports)):
            raise Problem(f'"abilities": "home_address" needs "ports": 1 to {MOST_PORTS} port numbers, each on its own (no ranges)')
        out["home_address"] = {"ports": list(ports),
                               "label": _text(home.get("label"), MAX_LABEL, '"home_address": "label"', False) or "Address"}
    if "settings" in data:
        out["settings"] = _card(data["settings"], bool(out.get("home_address")))
    if "page" in data:
        out["page"] = _page(data["page"], api, bool(out.get("background")))
    if "address" in data:
        if data["address"] is not True:
            raise Problem('"abilities": "address" is true, or left out')
        if api is None or api < PAGE_API:
            raise Problem(f'"abilities": "address" needs "api": {PAGE_API} or more in the manifest')
        if not out.get("background"):
            raise Problem('"abilities": "address" needs "background": true (the address is given to its background task)')
        out["address"] = True
    if "hardware" in data:
        out["hardware"] = _hardware(data["hardware"], api, bool(out.get("background")))
    if out.get("page") and (why := page_conflict(out)):
        raise Problem(why)
    return out


def page_conflict(abilities: dict, secrets=()) -> str | None:
    """Why a module with a page can't have what else it asks for, or None. Its page can reach the internet from the
    owner's browser, so the module may keep no secrets (``Module.secrets``, a "secret" field) and may have no
    home-network address and no hardware: nothing it could pass on that the owner didn't see on the review."""
    asks = abilities or {}
    if not asks.get("page"):
        return None
    for key, words in PAGE_EXCLUDES.items():
        if asks.get(key):
            return (f'"abilities": a module with a "page" can\'t also ask for "{key}" ({words}): its page can reach the '
                    "internet from the browser it is opened in")
    named = [str(n) for n in secrets or ()] + [f["name"] for f in (asks.get("settings") or {}).get("fields", [])
                                              if f.get("type") == "secret"]
    if named:
        return (f'a module with a "page" can\'t keep secrets (it names {", ".join(sorted(set(named)))} in its secrets): '
                "its page can reach the internet from the browser it is opened in")
    return None


def page_tick(new: dict, old: dict | None = None) -> str | None:
    """The page's second tick (``PAGE_TICK``) when it is needed: a module that asks for a page, unless the version
    installed already had one (and its tick)."""
    if not (new or {}).get("page") or (old or {}).get("page"):
        return None
    return PAGE_TICK


def _page(asked, api, background: bool) -> dict:
    """The "page" ability, checked and tidied: {"file": "page.html", "title": "Drawing wall"}. Raises ``Problem``."""
    if api is None or api < PAGE_API:
        raise Problem(f'"abilities": "page" needs "api": {PAGE_API} or more in the manifest')
    shape = '{"file": "page.html", "title": "Drawing wall"}'
    if not isinstance(asked, dict) or set(asked) != {"file", "title"}:
        raise Problem(f'"abilities": "page" is {shape}')
    if not isinstance(asked["file"], str) or not PAGE_FILE.match(asked["file"]):
        raise Problem('"abilities": "page": "file" is the name of an .html file at the top of the module\'s folder, '
                      'like page.html (lower-case letters, digits, - and _)')
    title = _text(asked["title"], MAX_PAGE_TITLE, '"abilities": "page": "title"')
    if any(c in title for c in "<>&\"`"):
        raise Problem('"abilities": "page": "title" is plain words, with no < > & " or `')
    if not background:
        raise Problem('"abilities": "page" needs "background": true (its page talks to the module\'s background task)')
    return {"file": asked["file"], "title": title}


def _hardware(asked, api, background: bool) -> dict:
    """The "hardware" ability, checked and tidied (hardware-scoping.md, sections 5 and 6). Raises ``Problem``."""
    if api is None or api < HARDWARE_API:
        raise Problem(f'"abilities": "hardware" needs "api": {HARDWARE_API} in the manifest')
    shape = '{"readings": [...], "buttons": [...], "gpio_in": [...], "i2c": [...]}'
    if not isinstance(asked, dict) or not asked or set(asked) - {"readings", "buttons", "gpio_in", "i2c"}:
        raise Problem(f'"abilities": "hardware" is {shape}, with at least one of them')
    out, names = {}, set()
    if "readings" in asked:
        from bongo.hardware.rules import UNITS   # the known kinds of reading (the pure rules, loaded only when asked)
        known, kinds = tuple(UNITS), asked["readings"]
        if (not isinstance(kinds, list) or not kinds or len(set(map(str, kinds))) != len(kinds)
                or not all(isinstance(k, str) for k in kinds)):
            raise Problem(f'"hardware": "readings" is a list of {", ".join(known)} (each once)')
        for kind in kinds:
            if kind not in known:
                raise Problem(f'"hardware": this Matrix has no reading called "{kind[:40]}" (it has {", ".join(known)}). '
                              "If the name is right, the module needs a newer Matrix: update it in Settings > Software")
        out["readings"] = [k for k in known if k in kinds]

    def devices(key: str, allowed: set, example: str) -> list:
        items = asked[key]
        if not isinstance(items, list) or not 1 <= len(items) <= MOST_DEVICES:
            raise Problem(f'"hardware": "{key}" is a list of 1 to {MOST_DEVICES}, each {example}')
        tidy = []
        for item in items:
            if not isinstance(item, dict) or set(item) - allowed or not {"name", "label"} <= set(item):
                raise Problem(f'"hardware": "{key}": each is {example}')
            name = item["name"]
            if not isinstance(name, str) or not NAME.match(name) or name in names:
                raise Problem(f'"hardware": a "name" is lower-case letters, digits and _ (up to 24, starting with a letter), '
                              f'each once across buttons, gpio_in and i2c: {str(name)[:40]!r}')
            names.add(name)
            tidy.append({"name": name, "label": _text(item["label"], MAX_LABEL, f'"hardware": {name}: "label"')})
        return tidy

    if "buttons" in asked:
        out["buttons"] = devices("buttons", {"name", "label"}, '{"name": "swap", "label": "Swap button"}')
    if "gpio_in" in asked:
        out["gpio_in"] = devices("gpio_in", {"name", "label", "pull", "edges"},
                                 '{"name": "door", "label": "Door switch", "pull": "up", "edges": "both"}')
        for tidy, item in zip(out["gpio_in"], asked["gpio_in"]):
            pull, edges = item.get("pull", "up"), item.get("edges", "both")
            if pull not in PULLS:
                raise Problem(f'"hardware": {tidy["name"]}: "pull" is one of {", ".join(PULLS)}')
            if edges not in EDGES:
                raise Problem(f'"hardware": {tidy["name"]}: "edges" is one of {", ".join(EDGES)}')
            tidy.update(pull=pull, edges=edges)
    if "i2c" in asked:
        from bongo.hardware import rules   # (pure: no device, no library)
        out["i2c"] = devices("i2c", {"name", "label", "addresses"},
                             '{"name": "co2", "label": "CO2 sensor (SCD40)", "addresses": ["0x62"]}')
        for tidy, item in zip(out["i2c"], asked["i2c"]):
            listed = item.get("addresses")
            if not isinstance(listed, list) or not 1 <= len(listed) <= MOST_ADDRESSES:
                raise Problem(f'"hardware": {tidy["name"]}: "addresses" is a list of 1 to {MOST_ADDRESSES} addresses '
                              'the device can be at, such as ["0x62"]')
            found = []
            for value in listed:
                if not isinstance(value, str):
                    raise Problem(f'"hardware": {tidy["name"]}: an address is written like "0x62"')
                if why := rules.i2c_refusal(value):
                    raise Problem(f'"hardware": {tidy["name"]}: {value[:10]} can\'t be used ({why})')
                address = _address(rules.parse_address(value))
                if address in found:
                    raise Problem(f'"hardware": {tidy["name"]}: {address} is listed twice')
                found.append(address)
            tidy["addresses"] = found
    if sum(len(out.get(key, ())) for key in RAW) > MOST_RAW:
        raise Problem(f'"hardware": at most {MOST_RAW} inputs and I2C devices together ("gpio_in" and "i2c")')
    if any(key in out for key in RAW) and not background:
        raise Problem('"abilities": "gpio_in" and "i2c" need "background": true (raw access is for the background task only)')
    return out


def _address(number: int) -> str:
    return f"0x{number:02X}"


def _card(card, has_home: bool) -> dict:
    if not isinstance(card, dict) or set(card) - {"fields", "table", "note"}:
        raise Problem('"abilities": "settings" is {"fields": [...], "table": {...}, "note": "..."}')
    fields = card.get("fields", [])
    if not isinstance(fields, list) or len(fields) > MOST_FIELDS:
        raise Problem(f'"abilities": "settings": "fields" is a list of up to {MOST_FIELDS} fields')
    out, seen = {"fields": []}, set()
    for field in fields:
        if not isinstance(field, dict) or set(field) - {"name", "type", "label", "default", "note", "limits", "choices", "max"}:
            raise Problem('"settings": a field is {"name", "type", "label"}, with "default", "note", "limits", "choices" or "max" if it needs them')
        name, kind = field.get("name"), field.get("type")
        if not isinstance(name, str) or not NAME.match(name) or name in seen:
            raise Problem(f'"settings": a field\'s "name" is lower-case letters, digits and _ (up to 24, starting with a letter), each once: {str(name)[:40]!r}')
        if name in RESERVED:
            raise Problem(f'"settings": "{name}" is the name of the home-network address\'s own field; call this one something else')
        if kind == "secret":
            raise Problem(f'"settings": {name}: a secret is a "text" field that the module names in MODULE.secrets (secrets=("{name}",))')
        if kind not in TYPES:
            raise Problem(f'"settings": {name}: this Matrix has no field type "{str(kind)[:40]}" (it has {", ".join(TYPES)})')
        seen.add(name)
        one = {"name": name, "type": kind, "label": _text(field.get("label"), MAX_LABEL, f'"settings": {name}: "label"')}
        if field.get("note") is not None:
            one["note"] = _text(field["note"], 200, f'"settings": {name}: "note"')
        if kind == "choice":
            choices = field.get("choices")
            if (not isinstance(choices, list) or not 1 <= len(choices) <= 20 or len(set(map(str, choices))) != len(choices)
                    or not all(isinstance(c, str) and c.strip() == c and 1 <= len(c) <= 40 and c.isprintable() for c in choices)):
                raise Problem(f'"settings": {name}: "choices" is a list of 1 to 20 short names')
            one["choices"] = list(choices)
        elif "choices" in field:
            raise Problem(f'"settings": {name}: only a "choice" field has "choices"')
        if kind in ("int", "number"):
            limits = field.get("limits")
            if (not isinstance(limits, list) or len(limits) != 2 or not all(_number(v) for v in limits) or limits[0] > limits[1]
                    or (kind == "int" and not all(isinstance(v, int) for v in limits))):
                raise Problem(f'"settings": {name}: a number needs "limits": [lowest, highest]')
            one["limits"] = list(limits)
        elif "limits" in field:
            raise Problem(f'"settings": {name}: only a number has "limits"')
        if kind == "text":
            most = field.get("max", MAX_TEXT)
            if not isinstance(most, int) or isinstance(most, bool) or not 1 <= most <= LONGEST_TEXT:
                raise Problem(f'"settings": {name}: "max" is a length from 1 to {LONGEST_TEXT}')
            one["max"] = most
        elif "max" in field:
            raise Problem(f'"settings": {name}: only a "text" field has "max"')
        start = {"text": "", "bool": False, "choice": one.get("choices", [""])[0]}.get(kind, one.get("limits", [0])[0])
        try:
            one["default"] = _value(one, field.get("default", start))
        except Problem as error:
            raise Problem(f'"settings": its "default": {error}') from None
        out["fields"].append(one)
    if card.get("table") is not None:
        table = card["table"]
        rows = table.get("rows") if isinstance(table, dict) else None
        if (not isinstance(table, dict) or set(table) - {"title", "rows"} or not isinstance(rows, list)
                or not 1 <= len(rows) <= MOST_ROWS or not all(isinstance(r, list) and len(r) in (1, 2) for r in rows)):
            raise Problem(f'"settings": "table" is {{"title": "...", "rows": [["what", "tag"], ...]}} (up to {MOST_ROWS} rows)')
        out["table"] = {"title": _text(table.get("title"), 40, '"settings": "table": "title"'),
                        "rows": [[_text(r[0], 80, '"settings": "table": a row'), _text(r[1], 16, '"settings": "table": a tag') if len(r) > 1 else ""]
                                 for r in rows]}
    if card.get("note") is not None:
        out["note"] = _text(card["note"], MAX_NOTE, '"settings": "note"')
    if not out["fields"] and not has_home and "table" not in out and "note" not in out:
        raise Problem('"abilities": "settings" has nothing in it')
    return out


def mark_secrets(abilities: dict, names) -> list[str]:
    """Make each field of the settings card that the module names in ``Module.secrets`` a secret (in place).
    Returns the ones that can't be: only a "text" field with nothing as its default can."""
    wrong = []
    for field in ((abilities or {}).get("settings") or {}).get("fields", []):
        if field["name"] not in (names or ()) or field["type"] == "secret":
            continue
        if field["type"] != "text" or field.get("default"):
            wrong.append(field["name"])
            continue
        field["type"] = "secret"
        field.pop("default", None), field.pop("max", None)
    return wrong


def fields(abilities: dict, assignments: bool = True) -> list[dict]:
    """Every field of a module's settings card: its home-network address first (two fields of the Matrix's
    own, so the gate knows exactly which setting is the address), then the ones it declared, then (``assignments``)
    the pin or address of each device it names under "hardware": the Matrix's own too, never given to its code."""
    out = []
    home = (abilities or {}).get("home_address")
    if home:
        out.append({"name": "address", "type": "host", "label": home["label"], "default": ""})
        out.append({"name": "port", "type": "port", "label": "Port", "default": home["ports"][0], "choices": list(home["ports"])})
    out += copy.deepcopy(((abilities or {}).get("settings") or {}).get("fields", []))
    return out + (hardware_fields(abilities) if assignments else [])


def hardware_fields(abilities: dict) -> list[dict]:
    """One assignment field for each button, input and I2C device the module names: which pin ("gpio") or which of
    its listed addresses ("i2c") the owner gives it. Nothing is assigned until the owner picks (``default`` None).
    First, for each kind of reading it asks for, which shared sensor it reads ("sensor"; None: the first set up that
    gives that kind)."""
    hw = (abilities or {}).get("hardware") or {}
    out = []
    for kind in hw.get("readings", []):
        out.append({"name": READING_FIELD + kind, "type": "sensor", "label": READING_WORDS[kind].capitalize(),
                    "device": "readings", "kind": kind, "default": None, "note": "Which shared sensor it reads"})
    for kind in ("buttons", "gpio_in"):
        for item in hw.get(kind, []):
            out.append({"name": HW + item["name"], "type": "gpio", "label": item["label"], "device": kind, "default": None,
                        "note": "The GPIO pin it is wired to"})
    for item in hw.get("i2c", []):
        out.append({"name": HW + item["name"], "type": "i2c", "label": item["label"], "device": "i2c", "default": None,
                    "choices": list(item["addresses"]), "note": "Its address on the I2C bus"})
    return out


def asks_hardware(abilities: dict) -> bool:
    return bool((abilities or {}).get("hardware"))


def raw_asked(abilities: dict) -> list[str]:
    """The names of the devices it wants raw access to (needing the second tick): [] for none."""
    hw = (abilities or {}).get("hardware") or {}
    return [item["name"] for kind in RAW for item in hw.get(kind, [])]


def spi_facts():
    """What the system says of SPI (``rules.read_overlay_facts``: it only looks), so GPIO7-11 can be offered while SPI
    is off. Read only while the hardware helper runs (step 7, Hardware on), as the display reads it for the helper;
    otherwise None, and they stay closed (inert when off: nothing is looked at)."""
    import sys
    service = sys.modules.get("bongo.hardware.service")
    if getattr(service, "_running", None) is None:
        return None
    from bongo.hardware import rules
    return rules.read_overlay_facts()


def raw_tick(abilities: dict) -> str | None:
    """The second tick's words: the design's sentence whenever it asks for an I2C device, a shorter one when it
    only watches inputs, None when it asks for no raw access."""
    hw = (abilities or {}).get("hardware") or {}
    return RAW_TICK if hw.get("i2c") else INPUTS_TICK if hw.get("gpio_in") else None


def raw_refusal(abilities: dict) -> str:
    """What an install without the second tick is told."""
    return f"Tick “{raw_tick(abilities).split(' (')[0]}” first."


def raw_granted(info: dict) -> list[str]:
    """The devices an installed module may really use raw: those its manifest asks for (``abilities.hardware``) AND
    that the owner agreed to with the second tick (``hardware_agreed["raw"]``, recorded by ``addons.install``).
    Step 7's broker must grant raw access from this alone, never from the manifest: a modules.json entry edited by
    hand to add "gpio_in" or "i2c" without a matching record gets nothing."""
    info = info if isinstance(info, dict) else {}
    agreed = info.get("hardware_agreed")
    agreed = agreed.get("raw") if isinstance(agreed, dict) else None
    if not isinstance(agreed, list):
        return []
    try:
        asked = raw_asked(info.get("abilities"))
    except (AttributeError, KeyError, TypeError):   # (a damaged entry: nothing)
        return []
    return [name for name in asked if name in agreed]


def has_card(abilities: dict) -> bool:
    return bool((abilities or {}).get("settings") or (abilities or {}).get("home_address") or hardware_fields(abilities))


def words(abilities: dict) -> list[dict]:
    """Each thing a module asks for, in plain words: for the import review, before "I trust" can be ticked,
    and for its row in Settings > Modules. [{"key", "title", "detail"}]."""
    out = []
    asks = abilities or {}
    if asks.get("background"):
        out.append({"key": "background", "title": "Keep working in the background",
                    "detail": "It runs all the time it is switched on, not only while one of its screens is showing."})
    if asks.get("stay"):
        out.append({"key": "stay", "title": "Keep the panel while something is live",
                    "detail": "Once its screen's turn comes, it may stay on past its time while it says something is live: "
                              "never in the sleep hours, at most 4 hours in any 12, and Next still moves on. "
                              "Its own settings say whether it asks."})
    said = {
        "status": ("See what the panel is doing", "Whether it's asleep or paused, its brightness and the name of the screen "
                                                  "that's playing. Never your settings, and never the picture."),
        "sleep": ("Put the panel to sleep and wake it", "The same as Sleep now and Wake now."),
        "brightness": ("Change the brightness", "As if set by hand: it stays until you switch back to Auto, or with Follow daylight on "
                                                     "until the next sunrise, sunset or sleep change."),
        "playback": ("Pause, resume and skip to the next screen", ""),
        "message": ("Show short messages on the panel", "A few words for a few seconds, like Show on the Matrix, or a pop-up "
                                                        "in its own look. Never in the sleep hours."),
    }
    for name in asks.get("controls", []):
        out.append({"key": f"controls.{name}", "title": said[name][0], "detail": said[name][1]})
    page = asks.get("page")
    if page:
        out.append({"key": "page", "title": f"Show a page on your dashboard ({page['title']})",
                    "detail": "Paired phones and computers open it from its row in Settings > Modules. The page runs in "
                              "that phone's or computer's browser and can reach the internet from there, so anything "
                              "this module knows could leave that way. It is kept apart from the rest of the "
                              "dashboard: it can't see your settings, your other modules or the Matrix's controls. The "
                              "module is told the name each phone or computer was paired with, and other phones and "
                              "computers with its page open may see yours (\"Also here: Mum\")."})
    if asks.get("address"):
        out.append({"key": "address", "title": "See this Matrix's web address",
                    "detail": "The name you reach the dashboard by, like kitchen.local, so it can show it on the panel."})
    home = asks.get("home_address")
    if home:
        ports = home["ports"]
        out.append({"key": "home_address", "title": "Connect to one device on your home network",
                    "detail": f"The one you name in its settings, on port {' or '.join(map(str, ports))}. "
                              "It can reach nothing else on your home network, and never this Matrix itself."})
    out += _hardware_words(asks.get("hardware") or {})
    secrets = [f["label"] for f in (asks.get("settings") or {}).get("fields", []) if f["type"] == "secret"]
    if secrets:
        out.append({"key": "settings.secret", "title": f"Keep {'a secret' if len(secrets) == 1 else 'secrets'} you type in ({', '.join(secrets)})",
                    "detail": "Kept on the Matrix and given to this module's code, which could send it to anywhere it can reach."})
    return out


def _and(items: list) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _hardware_words(hw: dict) -> list[dict]:
    """The review's wording for "hardware" (hardware-scoping.md, sections 5 and 6). Raw access ("raw": True) is
    listed under the second tick. An I2C address with a risk gets its warning, naming the address."""
    out = []
    if hw.get("readings"):
        out.append({"key": "hardware.readings", "title": f"Read this room's {_and([READING_WORDS[k] for k in hw['readings']])}",
                    "detail": "From sensors on this Matrix. It could send them to the sites it lists."})
    if hw.get("buttons"):
        labels = [b["label"] for b in hw["buttons"]]
        many = len(labels) > 1
        out.append({"key": "hardware.buttons", "title": "Use buttons you connect" if many else "Use a button you connect",
                    "detail": f"You choose the pin{'s' if many else ''} ({', '.join(labels)}). Presses go only to this module."})
    if hw.get("i2c"):
        from bongo.hardware import rules   # (pure: only its wording and its address rules)
    for item in hw.get("i2c", []):
        warnings = [{"address": a, "text": rules.i2c_warning(a)} for a in item["addresses"] if rules.i2c_warning(a)]
        at = (f"at {item['addresses'][0]}" if len(item["addresses"]) == 1
              else f"at the address you choose ({' or '.join(item['addresses'])})")
        detail = (f"The device is {at}. This module can read it and change its settings. Some changes can damage it "
                  "permanently or stop it working until it is unplugged. It can't reach any other device.")
        detail += "".join(f" At {w['address']}: {w['text']}" for w in warnings)
        out.append({"key": f"hardware.i2c.{item['name']}", "raw": True, "warnings": warnings,
                    "title": f"Talk directly to one device on this Matrix's I2C bus: {item['label']}", "detail": detail})
    for item in hw.get("gpio_in", []):
        out.append({"key": f"hardware.gpio_in.{item['name']}", "raw": True,
                    "title": f"Watch a switch you connect: {item['label']}",
                    "detail": "It sees each time it opens or closes, and could tell the sites it lists."})
    return out


def review(abilities: dict, enabled: bool) -> dict | None:
    """What the import review says of "hardware" beyond each thing it asks (``words``), or None if it asks for none:
    that it is experimental, whether Hardware is on on this Matrix (off, the module still installs and its request is
    still recorded), and the second tick when it asks for raw access."""
    if not asks_hardware(abilities):
        return None
    raw = raw_asked(abilities)
    return {"on": bool(enabled), "experimental": EXPERIMENTAL,
            **({} if enabled else {"off": f"{HARDWARE_OFF} (Settings > Device > Hardware). It can still be installed, "
                                          "but it gets no readings, presses or devices until Hardware is switched on."}),
            "raw": raw, **({"raw_tick": raw_tick(abilities)} if raw else {})}


def added(new: dict, old: dict) -> list[dict]:
    """What a new version asks for that the one installed didn't (an update is approved again with these said)."""
    had = {w["key"]: w for w in words(old)}
    more = [w for w in words(new) if not w["key"].startswith(HW)
            and (w["key"] not in had or w["title"] != had[w["key"]]["title"])]
    was, now = (old or {}).get("home_address"), (new or {}).get("home_address")
    if was and now and set(now["ports"]) - set(was["ports"]) and not any(w["key"] == "home_address" for w in more):
        more += [w for w in words(new) if w["key"] == "home_address"]
    more_hw = _hardware_grown((new or {}).get("hardware") or {}, (old or {}).get("hardware") or {})
    more += [w for w in words(new) if w["key"] in more_hw]
    return more


def _hardware_grown(new: dict, old: dict) -> set:
    """The keys of the hardware words to ask again: a reading, a button, an input or a device it didn't ask for,
    an I2C device that may now be at another address, and a device that now calls itself something else."""
    grown = set()
    if set(new.get("readings", [])) - set(old.get("readings", [])):
        grown.add("hardware.readings")
    had = {b["name"]: b["label"] for b in old.get("buttons", [])}
    if any(had.get(b["name"]) != b["label"] for b in new.get("buttons", [])):   # (a new one, or one renamed)
        grown.add("hardware.buttons")
    for kind in RAW:
        before = {item["name"]: item for item in old.get(kind, [])}
        for item in new.get(kind, []):
            was = before.get(item["name"])
            if (was is None or was["label"] != item["label"]
                    or set(item.get("addresses", [])) - set(was.get("addresses", []))
                    or (item.get("pull"), item.get("edges")) != (was.get("pull"), was.get("edges"))):
                grown.add(f"hardware.{kind}.{item['name']}")
    return grown


# -- a value typed into a module's settings ----------------------------------------------------------------
def host(value) -> str:
    """A home-network address as typed: a name or an IP address, nothing else ("" for none). Raises ``Problem``.
    Whether a name really is on the home network is decided when the module connects (bongo/sandbox/gate.py)."""
    if not isinstance(value, str):
        raise Problem("type a name or an IP address")
    text = value.strip().lower()
    if not text:
        return ""
    if "://" in text or "/" in text or "@" in text or " " in text:
        raise Problem("just the name or IP address of the device (no http://, no path)")
    try:
        ip = ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        ip = None
    if ip is None:
        if re.fullmatch(r"[^:\[\]]+:\d{1,5}", text):
            raise Problem("just the name or IP address: the port has its own box")
        if len(text) > 253 or not HOST.match(text) or text.replace(".", "").isdigit():
            raise Problem("that isn't a name or an IP address")
        return text.rstrip(".")
    from bongo.sandbox.gate import home_reason
    why = home_reason(str(ip))
    if why:
        raise Problem(f"{ip} {why}")
    return str(ip)


def _value(field: dict, value):
    kind, name = field["type"], field["label"]
    if kind == "bool":
        if not isinstance(value, bool):
            raise Problem(f"{name}: on or off")
        return value
    if kind in ("int", "number"):
        if not _number(value) or (kind == "int" and not isinstance(value, int)):
            raise Problem(f"{name}: a {'whole ' if kind == 'int' else ''}number")
        low, high = field["limits"]
        if not low <= value <= high:
            raise Problem(f"{name}: from {low} to {high}")
        return value
    if kind == "choice":
        if value not in field["choices"]:
            raise Problem(f"{name}: one of {', '.join(field['choices'])}")
        return value
    if kind == "port":
        if isinstance(value, bool) or value not in field["choices"]:
            raise Problem(f"{name}: {' or '.join(map(str, field['choices']))}")
        return value
    if kind == "host":
        try:
            return host(value)
        except Problem as error:
            raise Problem(f"{name}: {error}") from None
    if kind == "gpio":      # a pin given to one of its devices (None: not yet). Whether it is free: ``Store.change``
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 27:
            raise Problem(f"{name}: a GPIO pin, by its number (GPIO0 to GPIO27)")
        return value
    if kind == "sensor":    # a shared sensor's id (None: the first set up that gives that kind). Whether it does: ``change``
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"sensor[0-9]{1,3}", value):
            raise Problem(f"{name}: one of the shared sensors set up in Device > Hardware")
        return value
    if kind == "i2c":       # one of the addresses the module listed for the device (None: not yet)
        if value is None:
            return None
        if value not in field["choices"]:
            raise Problem(f"{name}: one of {', '.join(field['choices'])}")
        return value
    most = field.get("max", MAX_TEXT)   # ("text"; a secret never comes this way: bongo.private checks and keeps it)
    if not isinstance(value, str) or len(value) > most or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Problem(f"{name}: up to {most} characters, on one line")
    return value.strip()


def status_text(value) -> str:
    """A module's one-line status, made safe to show: plain text on one line, no longer than ``MAX_STATUS``."""
    text = _one_line(value)
    return text[:MAX_STATUS - 1] + "…" if len(text) > MAX_STATUS else text


def _one_line(value) -> str:
    """``value`` as plain text on one line, not yet cut (what's far past the cut is dropped, so it can't be huge)."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)[:16 * MAX_STATUS]).split())


class Store:
    """Every imported module's own settings (``file``: {id: {name: value}}), and each one's latest status line
    (kept in memory only). A secret among them isn't in that file: bongo/private.py keeps it."""

    def __init__(self):
        self.lock = threading.RLock()
        self._kept = None             # what the file holds, once read
        self._at = None               # (path, mtime...) it was read at
        self.statuses: dict[str, dict] = {}
        from bongo.sandbox.modlog import Statuses
        self.logged = Statuses()      # what each status line was when it was last said in the Logs

    @staticmethod
    def file() -> Path:
        from bongo import addons
        return addons.DATA / "module-settings.json"

    def _load(self) -> dict:
        path = self.file()
        try:
            st = path.stat()
            at = (str(path), st.st_mtime_ns, st.st_ino, st.st_size)
        except OSError:
            at = (str(path), None)
        if self._kept is None or at != self._at:
            try:
                kept = json.loads(path.read_text()) if at[1] is not None else {}
            except (OSError, ValueError):
                kept = {}
            self._kept = {k: v for k, v in kept.items() if isinstance(v, dict)} if isinstance(kept, dict) else {}
            self._at = at
        return self._kept

    def _save(self, kept: dict) -> None:
        from bongo import private
        path = self.file()
        if kept:
            private.write(path, json.dumps(kept, indent=1))
        else:
            path.unlink(missing_ok=True)
        self._kept, self._at = None, None

    def values(self, module_id: str, abilities: dict | None = None) -> dict:
        """The module's settings as its own process is given them, its saved secrets among them ("" for one
        not saved): never sent to a browser. ``abilities``: as installed (read from there when left out)."""
        from bongo import private
        if abilities is None:
            from bongo import addons
            abilities = (addons.installed().get(module_id) or {}).get("abilities") or {}
        with self.lock:   # (a pin or an address given to its hardware is the Matrix's, never the module's)
            out = {k: v for k, v in (self._load().get(module_id) or {}).items() if not k.startswith(HW)}
        names = [f["name"] for f in fields(abilities) if f["type"] == "secret"]
        if names:   # (asked for by name, the way a screen's are: bongo.private.secrets_of)
            saved = private.secrets_of(types.SimpleNamespace(id=module_id, secrets=names))
            out.update({name: saved.get(name, "") for name in names})
        return out

    def adopt(self, module_id: str, abilities: dict) -> dict:
        """Installed or updated: keep what was typed before where the new version still has that field (and the
        value still fits), and fill in the rest from its defaults. A module with no settings keeps none.
        (Its secrets stay where they are, by name: bongo/private.py.)"""
        with self.lock:
            kept = dict(self._load())
            had = kept.get(module_id) or {}
            new = {}
            for field in fields(abilities):
                name = field["name"]
                if field["type"] == "secret":
                    continue
                try:
                    new[name] = _value(field, had[name]) if name in had else field.get("default", "")
                except Problem:
                    new[name] = field.get("default", "")
            if fields(abilities):
                kept[module_id] = new
            else:
                kept.pop(module_id, None)
            if kept != self._load():
                self._save(kept)
            return new

    def _offered(self, module_id: str, field: dict, panel: dict | None) -> dict:
        """What a hardware field may be given: the free pins, or its addresses with the warnings (an address with a
        warning is never the one suggested), less what other modules have."""
        from bongo.hardware import rules   # (pure)
        if field["type"] == "sensor":
            return {"sensors": [{"id": s["id"], "name": s["name"], "driver": rules.DRIVERS[s["driver"]]["label"],
                                 "address": s["address"]} for s in SENSORS.all() if field["kind"] in rules.DRIVERS[s["driver"]]["kinds"]]}
        others = self.assignments(but=module_id)
        if field["type"] == "gpio":
            panel = panel if isinstance(panel, dict) else {}
            gpio = rules.gpio_rules(panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel", 1), spi_facts())
            taken = {a["pin"]: a["module_name"] for a in others if "pin" in a}
            return {"pins": [p for p in gpio.free if p not in taken], "taken": taken,
                    **({} if gpio.available else {"unavailable": gpio.reason})}
        taken = {a["address"]: a["module_name"] for a in others if "address" in a}
        return {"warnings": {a: rules.i2c_warning(a) for a in field["choices"] if rules.i2c_warning(a)}, "taken": taken,
                "suggest": next((a for a in field["choices"] if rules.i2c_default_ok(a) and a not in taken), None)}

    def snapshot(self, module_id: str):
        """The module's saved settings as they are now (None: it has none), for ``restore``."""
        with self.lock:
            had = self._load().get(module_id)
            return None if had is None else json.loads(json.dumps(had))

    def restore(self, module_id: str, had) -> None:
        """Put back what ``snapshot`` returned (an install that failed after ``adopt``)."""
        with self.lock:
            kept = dict(self._load())
            if had is None:
                kept.pop(module_id, None)
            else:
                kept[module_id] = had
            if kept != self._load():
                self._save(kept)

    def change(self, module_id: str, abilities: dict, sent: dict, panel: dict | None = None) -> dict:
        """Save what the dashboard sent ({name: value}). A field left out stays as it is; a secret sent as ""
        or null is cleared. Raises ``Problem`` (nothing saved) if any value isn't right. ``panel``: the config's
        "panel" section, which the pins given to its hardware are checked against (``hardware_problem``).
        Returns what changed, for the Logs: {"names": the fields whose value changed (never a secret's name, never a
        value), "secrets": how many secrets were saved or cleared}."""
        from bongo import private
        if not isinstance(sent, dict):
            raise Problem("send the settings as an object")
        known = {f["name"]: f for f in fields(abilities)}
        if unknown := sorted(set(map(str, sent)) - set(known)):
            raise Problem(f"it has no setting called {', '.join(unknown)[:80]}")
        with self.lock:
            new, secrets = self.adopt(module_id, abilities), {}
            old, moved = dict(new), []
            for name, value in sent.items():
                field = known[name]
                if field["type"] == "sensor":
                    value = _value(field, value)
                    if value is not None and value not in [s["id"] for s in self._offered(module_id, field, panel)["sensors"]]:
                        raise Problem(f"{field['label']}: that sensor isn't set up, or doesn't give the {READING_WORDS[field['kind']]}")
                    new[name] = value
                elif field["type"] in ("gpio", "i2c"):
                    value = _value(field, value)
                    if value is not None and value != old.get(name):   # (one kept as it was isn't checked again)
                        moved.append(field)
                    new[name] = value
                elif field["type"] != "secret":
                    new[name] = _value(field, value)
                elif value in (None, ""):
                    secrets[name] = None
                else:
                    try:
                        secrets[name] = private.clean(value)
                    except ValueError as error:
                        raise Problem(f"{field['label']}: {error}") from None
            # every pin or address it was given, checked against all of the save at once (so the order the fields
            # came in doesn't matter): one may take a pin another of its devices had if that one is cleared or moves
            # on to a free pin, but pins swapped round in one save are still refused (clear one first)
            for field in moved:
                name = field["name"]
                ours = [v for k, v in new.items() if k.startswith(HW) and k != name and v is not None]
                value, seen = new[name], {name}
                while (had := next((k for k, v in old.items() if k.startswith(HW) and k not in seen and v is not None
                                    and v == value), None)) is not None and new.get(had) is not None:
                    if new[had] == old.get(name):   # (round in a circle: back to the pin this one had)
                        ours.append(new[name])
                        break
                    seen.add(had)
                    value = new[had]
                if why := self.hardware_problem(module_id, field, new[name], panel, ours):
                    raise Problem(f"{field['label']}: {why}")
            kept = dict(self._load())
            kept[module_id] = new
            self._save(kept)
            changed = sum(1 for name, value in secrets.items() if value is not None or private.saved(module_id, name))
            for name, value in secrets.items():   # (each checked above: nothing is half saved)
                if value is None:
                    private.forget(module_id, name)
                else:
                    private.keep(module_id, name, value)
        return {"names": [name for name in new if name in sent and new[name] != old.get(name)], "secrets": changed}

    # -- the pins and addresses given to modules' hardware: each to one module only ---------------------------
    def assignments(self, but: str | None = None) -> list[dict]:
        """Every pin and address given to an installed module's hardware (but ``but``'s), as bongo.hardware.rules
        takes them: [{"module", "module_name", "name", "kind": "button", "gpio_in" or "i2c", "pin" or "address"}]. A module that has
        been removed has none (its settings went with it): what it had is free again."""
        from bongo import addons
        from bongo.hardware import rules   # (pure)
        out = []
        with self.lock:
            kept = self._load()
            for module_id, info in sorted(addons.installed().items()):
                if module_id == but or not isinstance(info, dict):
                    continue
                values = kept.get(module_id) or {}
                for field in hardware_fields(info.get("abilities") or {}):
                    value = values.get(field["name"])
                    if value is None or field["type"] == "sensor":   # (a shared sensor is no one's: it isn't assigned)
                        continue
                    try:   # (a damaged settings file: a value that isn't a pin or an address at all is no one's;
                        # an address it never listed is still said, so the helper can say why it isn't given)
                        if field["type"] == "i2c":
                            rules.parse_address(value if isinstance(value, str) else None)
                        else:
                            value = _value(field, value)
                    except (Problem, ValueError, TypeError):
                        continue
                    kind = {"buttons": "button"}.get(field["device"], field["device"])
                    out.append({"module": module_id, "module_name": str(info.get("name") or module_id),
                                "name": field["name"][len(HW):], "kind": kind,
                                **({"address": value} if kind == "i2c" else {"pin": value})})
        return out

    def hardware_problem(self, module_id: str, field: dict, value, panel: dict | None, ours: list) -> str | None:
        """Why ``value`` can't be given to this field of ``module_id``'s card, or None. A pin must be one of the
        free inputs the panel's wiring leaves (bongo.hardware.rules, which fails closed); an address must not be
        refused. Neither may be given to another module, or to another of this module's own devices (``ours``: the
        pins and addresses they keep)."""
        from bongo.hardware import rules   # (pure: no device, no library)
        others = self.assignments(but=module_id)
        if field["type"] == "gpio":
            panel = panel if isinstance(panel, dict) else {}
            # (GPIO7-11 only while the hardware helper runs and SPI was checked to be off: ``spi_facts``)
            why = rules.gpio_refusal(value, rules.gpio_rules(panel.get("hardware_mapping"), panel.get("rows"),
                                                             panel.get("parallel", 1), spi_facts()))
            if why:
                return why
            taken = next((a["module_name"] for a in others if a.get("pin") == value), None)
            if taken or value in ours:
                return f"GPIO{value} is already given to {'another of its devices' if not taken else taken}"
            return None
        if why := rules.i2c_refusal(value):
            return why
        shared = SENSORS.at(value)
        if shared is not None:                                     # (exclusive against the shared sensors too)
            return f"{value} is set up as a shared sensor ({shared['name']}) in Device > Hardware"
        taken = next((a["module_name"] for a in others if a.get("address") == value), None)
        if taken or value in ours:
            return f"{value} is already given to {'another of its devices' if not taken else taken}"
        return None

    def forget(self, module_id: str) -> None:
        """The module has been removed: its settings go (``addons.remove`` clears its secrets, with any others)."""
        with self.lock:
            kept = dict(self._load())
            if kept.pop(module_id, None) is not None:
                self._save(kept)
            self.statuses.pop(module_id, None)

    def public(self, module_id: str, abilities: dict, panel: dict | None = None) -> dict:
        """The settings card as the dashboard shows it: a secret is only ever "set" or not, never its value. A
        hardware field says what may be picked (``panel``: the config's "panel" section, for the free pins)."""
        from bongo import private
        with self.lock:
            values = dict(self._load().get(module_id) or {})
        shown = []
        for field in fields(abilities):
            one = {k: v for k, v in field.items() if k != "default"}
            if field["type"] == "secret":
                one["set"] = private.saved(module_id, field["name"])
            else:
                one["value"] = values.get(field["name"], field.get("default", ""))
            if field["type"] in ("gpio", "i2c", "sensor"):
                one.update(self._offered(module_id, field, panel))
            shown.append(one)
        card = (abilities or {}).get("settings") or {}
        return {"fields": shown, **({"table": card["table"]} if card.get("table") else {}),
                **({"note": card["note"]} if card.get("note") else {})}

    # -- the status line -----------------------------------------------------------------------------------
    def say(self, module_id: str, text, ok: bool = True, by: str = "module") -> None:
        """A module's status line (``by`` "module": what it reported; "matrix": the Matrix speaking of it).
        Never with one of its secrets in it."""
        from bongo import private
        text = status_text(private.hide(module_id, _one_line(text)))   # (secrets hidden first: a cut could leave half of one)
        with self.lock:
            if text:
                self.statuses[module_id] = {"text": text, "ok": bool(ok), "by": by, "at": time.time()}
            else:
                self.statuses.pop(module_id, None)
        # In the Logs when it changes (bongo/sandbox/modlog.py: not at every tick, the numbers in it aside). The Matrix's
        # own words ("Not running: ...") are logged where they are said (bongo/sandbox/background.py).
        if not text:
            self.logged.forget(module_id)
        elif by == "module" and self.logged.changed(module_id, text, bool(ok)):
            from bongo.sandbox.modlog import STATUS_WINDOW, logger
            allowed, left_out = self.logged.allowed(module_id)   # (one flapping every tick: a few lines, then quiet)
            if left_out:
                logger(module_id).info("... %d more status change%s of module %s not logged (in %d minutes)", left_out,
                                       "" if left_out == 1 else "s", module_id, STATUS_WINDOW // 60)
            if allowed:
                logger(module_id).info("module %s says: %s" if ok else "module %s says there is a problem: %s", module_id, text)

    def status(self, module_id: str) -> dict | None:
        with self.lock:
            one = self.statuses.get(module_id)
            return dict(one) if one else None


STORE = Store()


# -- the shared sensors (hardware-scoping.md, sections 5 and 7): set up once by the owner, read by any granted module ------
READING_FIELD = HW + "readings."      # a card's choice of sensor for a kind: "hardware.readings.temperature" (step 8's UI)
MOST_SENSORS = 8
MAX_SENSOR_NAME = 30


class Sensors:
    """The owner's shared sensors ({"sensors": [{"id", "name", "driver", "address"}]}), in a file of this Matrix's own
    (``file``): never in a backup, like the Hardware switch. Only the pure ``bongo.hardware.rules`` is used. An address
    is either a shared sensor or given to one module for direct access, never both (``Store.hardware_problem``)."""

    def __init__(self):
        self.lock = threading.RLock()

    @staticmethod
    def file() -> Path:
        from bongo import addons
        return addons.DATA / "hardware-sensors.json"

    def all(self) -> list[dict]:
        from bongo.hardware import rules
        try:
            kept = json.loads(self.file().read_text())
        except (OSError, ValueError):
            return []
        listed = kept.get("sensors") if isinstance(kept, dict) else None
        out, seen = [], set()
        for s in listed if isinstance(listed, list) else []:
            try:   # (a damaged entry is left out: it is never read)
                ok = (isinstance(s, dict) and isinstance(s.get("id"), str) and re.fullmatch(r"sensor[0-9]{1,3}", s["id"])
                      and s.get("driver") in rules.DRIVERS and isinstance(s.get("name"), str)
                      and rules.parse_address(s.get("address")) in rules.DRIVERS[s["driver"]]["addresses"]
                      and s["id"] not in seen and f"0x{rules.parse_address(s['address']):02x}" not in {x["address"] for x in out})
            except (ValueError, TypeError):
                ok = False
            if ok:
                seen.add(s["id"])
                out.append({"id": s["id"], "name": s["name"][:MAX_SENSOR_NAME], "driver": s["driver"],
                             "address": f"0x{rules.parse_address(s['address']):02x}"})
        return out[:MOST_SENSORS]

    def _used(self) -> int:
        """The highest id number ever given (kept in the file), so an id is never given to another chip."""
        try:
            kept = json.loads(self.file().read_text())
            last = kept.get("last") if isinstance(kept, dict) else 0
            return last if isinstance(last, int) and not isinstance(last, bool) and 0 <= last <= 999 else 0
        except (OSError, ValueError):
            return 0

    def _save(self, sensors: list, last: int | None = None) -> None:
        from bongo import private
        last = self._used() if last is None else last
        if sensors or last:
            private.write(self.file(), json.dumps({"sensors": sensors, "last": last}, indent=1))
        else:
            self.file().unlink(missing_ok=True)

    def at(self, address) -> dict | None:
        from bongo.hardware import rules
        try:
            address = rules.parse_address(address)
        except ValueError:
            return None
        return next((s for s in self.all() if rules.parse_address(s["address"]) == address), None)

    @staticmethod
    def _name(name) -> str:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_SENSOR_NAME \
                or any(not c.isprintable() for c in name):
            raise Problem(f"give it a name of up to {MAX_SENSOR_NAME} characters, on one line")
        return name.strip()

    def add(self, address, driver, name) -> dict:
        """Set up the chip at ``address`` as a shared sensor read by ``driver``. Raises ``Problem``."""
        from bongo.hardware import rules
        try:
            number = rules.parse_address(address)
        except ValueError as error:
            raise Problem(str(error)) from None
        text = f"0x{number:02x}"
        if not isinstance(driver, str) or driver not in rules.DRIVERS:
            raise Problem(f"there is no driver called {str(driver)[:20]!r} (there are {', '.join(rules.DRIVERS)})")
        if number not in rules.DRIVERS[driver]["addresses"]:
            raise Problem(f"a {rules.DRIVERS[driver]['label']} is never at {text}")
        if why := rules.i2c_refusal(number):
            raise Problem(why)
        name = self._name(name)
        with self.lock:
            sensors = self.all()
            if self.at(number) is not None:
                raise Problem(f"{text} is already a shared sensor")
            if len(sensors) >= MOST_SENSORS:
                raise Problem(f"at most {MOST_SENSORS} shared sensors")
            given = next((a for a in STORE.assignments() if a["kind"] == "i2c" and rules.parse_address(a["address"]) == number), None)
            if given is not None:
                raise Problem(f"{text} is given to {given['module_name']} for direct access: clear it in that module's card first")
            used = {s["id"] for s in sensors}
            last = max([self._used()] + [int(i[6:]) for i in used])
            # (never an id given before, so a card's choice can't come to mean another chip; past 999, a free one)
            number = last + 1 if last < 999 else next(k for k in range(1, 1000) if f"sensor{k}" not in used)
            sensor = {"id": f"sensor{number}", "name": name, "driver": driver, "address": text}
            self._save(sensors + [sensor], max(last, number))
            return sensor

    def rename(self, sensor_id: str, name) -> None:
        name = self._name(name)
        with self.lock:
            sensors = self.all()
            if not any(s["id"] == sensor_id for s in sensors):
                raise KeyError(sensor_id)
            self._save([{**s, "name": name} if s["id"] == sensor_id else s for s in sensors])

    def remove(self, sensor_id: str) -> None:
        """A card that chose it reads the first other sensor of the kind from now on (``reading_routes``)."""
        with self.lock:
            sensors = self.all()
            if not any(s["id"] == sensor_id for s in sensors):
                raise KeyError(sensor_id)
            self._save([s for s in sensors if s["id"] != sensor_id])


SENSORS = Sensors()


def reading_routes(sensors: list | None = None) -> dict:
    """Which shared sensor each installed module reads for each kind it asked for: {module id: {kind: sensor id}}.
    The one its card names (``READING_FIELD`` + kind) if that sensor still gives the kind, otherwise the first set up
    that does. A kind no sensor gives isn't there (the module's reading is None)."""
    from bongo import addons
    from bongo.hardware import rules
    sensors = SENSORS.all() if sensors is None else sensors
    out = {}
    with STORE.lock:
        kept = STORE._load()
    for module_id, info in sorted(addons.installed().items()):
        kinds = (((info or {}).get("abilities") or {}).get("hardware") or {}).get("readings") if isinstance(info, dict) else None
        if not kinds:
            continue
        values, route = kept.get(module_id) or {}, {}
        for kind in kinds:
            giving = [s["id"] for s in sensors if kind in rules.DRIVERS[s["driver"]]["kinds"]]
            chosen = values.get(READING_FIELD + kind)
            if chosen in giving:
                route[kind] = chosen
            elif giving:
                route[kind] = giving[0]
        out[module_id] = route
    return out
