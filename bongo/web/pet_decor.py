"""The Decor card's side of the dashboard (the Pet module's settings): what each pet can furnish its home with,
the card's live 64x32 preview of a choice not saved yet, and "Show on the Matrix" (council D4: the room on the
panel for 30 seconds).

    GET  /api/pet/decor                       every animal's slots and options (with their pictures), labels,
                                              its own home's choices (Reset) and each theme for it
    GET  /api/pet/decor/preview.png?kind=&decor=&t=   one frame of that pet at home with that decor, 64x32
    POST /api/pet/decor/show  {kind, decor}   that pet at home with that decor on the panel for 30 s
    GET  /api/pet/decor/show?token=           whether it is still there, and if not why (ended early: a Save, another
                                              browser, a failed draw); Stop is DELETE /api/panel-preview {token}

Choices are saved like the rest of the pet, in ``pet.decor`` (PUT /api/config; bongo/pets.py checks them). The
preview and the panel are checked the same way, and neither saves anything. All behind pairing.
"""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import io
import json
import logging
import threading
import time
from functools import lru_cache

from flask import jsonify, request, send_file

from bongo import config as cfg, pets
from bongo.module import Context
from bongo.panelpreview import LAPSE, Held, Stuck

log = logging.getLogger("bongo.web")


def _png(img) -> str:
    out = io.BytesIO()
    img.save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


@lru_cache(maxsize=1)
def catalogue() -> dict:
    """What the Decor card offers, the same for every page (built once: the art doesn't change while running)."""
    from bongo.modules.pet import decor
    index = decor.index()
    if not index:
        return {"slots": [], "themes": [], "kinds": {}, "options": {}, "boxes": {}}
    options = {slot: {oid: {"name": o["name"], "tile": _png(decor.tile(slot, oid))}
                      for oid, o in index["options"][slot].items() if slot not in ("wallpaper", "floor")}
               for slot in index["options"]}
    for slot in ("wallpaper", "floor"):
        options[slot] = {oid: {"name": o["name"], "tile": _png(decor.tile(slot, oid))}
                         for oid, o in index["options"][slot].items()}
    boxes = {}   # where each slot's pieces are in the 64x32 home: tapping the preview there picks that slot's next one
    for slot, opts in index["options"].items():
        rects = [f for o in opts.values() for f in o["frames"]]
        if rects:
            boxes[slot] = [min(r[4] for r in rects), min(r[5] for r in rects),
                           max(r[4] + r[2] for r in rects), max(r[5] + r[3] for r in rects)]
    kinds = {}
    for kind in pets.kinds():
        rules = index["kinds"].get(kind)
        if not rules:
            continue
        own = {}   # wallpaper and floor "home": the home's own wall or floor, called Default (council 30 Nov)
        for slot in ("wallpaper", "floor"):
            if "home" in rules["slots"].get(slot, ()):
                own[slot] = {"name": "Default",
                             "tile": _png(decor.tile(slot, "home", kind))}
        kinds[kind] = {"title": pets.title(kind), "group": pets.group(kind), "home": rules["home"],
                       "slots": rules["slots"], "labels": rules["labels"], "default": pets.decor_default(kind),
                       "own": own, "themes": {t: pets.decor_theme(kind, t) for t in index["themes"]}}
    return {"slots": [{"id": s, "name": index["names"][s]} for s in index["slots"]],
            "themes": [{"id": t, "name": index["themes"][t]["name"]} for t in index.get("theme_order", sorted(index["themes"]))],
            "options": options, "kinds": kinds, "order": [k for k in pets.ORDER if k in kinds], "boxes": boxes,
            "seconds": round(LAPSE)}   # council D4: 30 s. Nobody renews the hold, so it lapses by itself after this


def register(app, *, modules, live, pairing, load, cookie, fonts=None) -> None:
    lock = threading.Lock()   # (a cached style keeps state between frames)

    def asked(sent) -> tuple:
        """(kind, its saved {slot: option}) as sent, or raises ValueError in a save's words."""
        kind = sent.get("kind")
        if kind not in pets.kinds():
            raise ValueError(f"kind: one of {', '.join(pets.kinds())}")
        decor = {} if sent.get("decor") is None else sent["decor"]   # (0, false or "" is refused, as a save refuses it)
        problems = pets.decor_problems({kind: decor})
        if problems:
            raise ValueError("; ".join(problems))
        return kind, decor

    def pet_for(kind: str, decor: dict) -> pets.Pet:
        """The saved pet with this decor, or (another animal's decor) that animal in its own colours and name."""
        saved = pets.of(load())
        if saved.kind != kind:
            saved = pets.Pet(kind=kind, name=pets.default_name(kind))
        return dataclasses.replace(saved, decor=pets.decor_of(kind, decor))

    @lru_cache(maxsize=8)
    def home_style(pet: pets.Pet):
        return modules["pet"].create("life", {"place": "house"},
                                     Context(width=64, height=32, fonts=fonts or Context().fonts, pet=pet, preview=True))

    @app.get("/api/pet/decor")
    def pet_decor():
        return jsonify(catalogue())

    @app.get("/api/pet/decor/preview.png")
    def pet_decor_preview():
        try:
            kind, decor = asked({"kind": request.args.get("kind"), "decor": json.loads(request.args.get("decor") or "{}")})
            t = float(request.args.get("t", time.time()))
            if not 0 <= t <= 4_102_444_800:
                raise ValueError("t: seconds since 1970, up to 2100")
        except RecursionError:   # (as /api/preview.png)
            return jsonify(error="decor: nested too deeply"), 422
        except (ValueError, TypeError) as error:
            return jsonify(error=str(error)), 422
        style = home_style(pet_for(kind, decor))
        with lock:
            img = style.render(dt.datetime.fromtimestamp(t, style.ctx.now().tzinfo))
        out = io.BytesIO()
        img.convert("RGB").save(out, "PNG")
        return send_file(io.BytesIO(out.getvalue()), mimetype="image/png", max_age=0)

    @app.post("/api/pet/decor/show")
    def pet_decor_show():
        sent = request.get_json(silent=True)
        try:
            kind, decor = asked(sent if isinstance(sent, dict) else {})
        except (ValueError, TypeError) as error:
            return jsonify(problems=[str(error)]), 422
        config = load()
        ctx = dataclasses.replace(cfg.context_factory(config)(), pet=pet_for(kind, decor), preview=True,
                                  **({"fonts": fonts} if fonts else {}))
        style = modules["pet"].create("life", {"place": "house"}, ctx)
        device = pairing.check(request.cookies.get(cookie)) or {}
        preview = live.preview
        who, name = str(device.get("id") or ""), str(device.get("name") or "A paired browser")
        try:
            try:
                token = preview.start(who, name, style, "pet", "life")
            except Held as held:
                if not held.same:   # someone else's preview stands; this browser's own (pressed again) starts afresh
                    raise
                token = preview.start(who, name, style, "pet", "life", take_over=True)
        except Held as held:
            return jsonify(error=f"{held}: try again when it has finished.", held=True), 409
        except Stuck as stuck:
            return jsonify(error=str(stuck)), 503
        log.info("decor shown on the panel by %s: %s %s", device.get("name"), kind, decor)
        return jsonify(ok=True, token=token, seconds=round(preview.lapse))

    @app.get("/api/pet/decor/show")
    def pet_decor_showing():
        token = request.args.get("token") or ""
        if live.preview.holding(token):
            return jsonify(on=True)
        reason, words = live.preview.ended(token)
        return jsonify(on=False, ended=reason, error=words)
