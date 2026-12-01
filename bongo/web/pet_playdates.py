"""The Playdates card's side of the dashboard (the Pet module's settings), and the calls Matrixes of one household make
to each other (bongo/playdates.py says how a visit goes).

For the Pet page (a paired browser):

    GET    /api/playdates                    the household, who's here, who's waiting, invites, this pet's own visit
    POST   /api/playdates/link/start {id}    that Matrix shows its PIN
    POST   /api/playdates/link {id, pin}     link with it (each pairs with the other)
    DELETE /api/playdates/link/<id>          forget the link (both sides)
    POST   /api/playdates/invite {id}        invite its pet over
    POST   /api/playdates/home {id}          send a visitor (or one waiting) home
    POST   /api/playdates/answer {id, yes}   answer an invite for this Matrix's pet
    POST   /api/playdates/come-home          bring this Matrix's pet home

The settings (allow, auto_accept, minutes) are saved with the pet (``pet.playdates``; PUT /api/config).

From another Matrix (a device of ``"scope": "matrix"``: the dashboard's guard lets it make these calls and no others):

    POST /api/playdates/peer/join {id, name, token}   (right after it paired with the PIN as a Matrix: its device
                                                     becomes that Matrix's; only a device paired as a Matrix may)
    POST /api/playdates/prove {id, nonce}         (no token: it shows this Matrix holds the token Matrix ``id`` gave it)
    GET  /api/playdates/peer/hello                POST /api/playdates/peer/invite {matrix}
    POST /api/playdates/peer/answer {yes, pet}    POST /api/playdates/peer/beat
    POST /api/playdates/peer/end {reason}         POST /api/playdates/peer/unlink   (also drops its own device here)
"""
from __future__ import annotations

import base64
import io
from functools import lru_cache

from flask import jsonify, request

from bongo.playdates import PlaydateError, clean_peer


@lru_cache(maxsize=64)
def face(kind: str, coat: str) -> str | None:
    from bongo.modules.pet.art import face as draw
    img = draw(kind, coat)
    if img is None:
        return None
    out = io.BytesIO()
    img.save(out, "PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def with_faces(status: dict) -> dict:
    """``status`` with each pet's face added (Service.status hands over copies, so the shared pets never change)."""
    def put(pet):
        if isinstance(pet, dict) and pet.get("kind"):
            pet["face"] = face(pet["kind"], pet.get("coat") or "")
    put(status.get("pet"))
    for key in ("household", "here", "waiting"):
        for row in status.get(key) or []:
            put(row.get("pet"))
    return status


def register(app, *, service, pairing, cookie) -> None:
    def sent() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def peer_id(data, key="id") -> str:
        peer = clean_peer(data.get(key))
        if peer is None:
            raise PlaydateError("Which Matrix?", 422)
        return peer

    def caller() -> str:
        """The Matrix making a peer call: the one its device was linked for."""
        device = pairing.check(request.cookies.get(cookie)) or {}
        peer = clean_peer(device.get("peer"))
        if peer is None:
            raise PlaydateError("not a Matrix", 403)
        return peer

    @app.errorhandler(PlaydateError)
    def refused(error):
        return jsonify(error=str(error)), error.status

    if service is None:   # (no playdates here: the card says so)
        @app.get("/api/playdates")
        def playdates_off():
            return jsonify(available=False)
        return

    # -- the Pet page ---------------------------------------------------------------------------------------------
    @app.get("/api/playdates")
    def playdates_status():
        return jsonify(available=True, **with_faces(service.status()))

    @app.post("/api/playdates/link/start")
    def playdates_link_start():
        service.link_start(peer_id(sent()))
        return jsonify(ok=True)

    @app.post("/api/playdates/link")
    def playdates_link():
        data = sent()
        pin = data.get("pin")
        if not isinstance(pin, str) or not pin.replace(" ", "").isdigit():
            raise PlaydateError("Type the 6 numbers on that Matrix's panel.", 422)
        try:
            service.link_finish(peer_id(data), pin)
        except PermissionError as error:   # (this Matrix has no room for another paired device)
            raise PlaydateError(str(error)) from error
        return jsonify(ok=True)

    @app.delete("/api/playdates/link/<peer>")
    def playdates_unlink(peer):
        service.unlink(peer_id({"id": peer}))
        return jsonify(ok=True)

    @app.post("/api/playdates/invite")
    def playdates_invite():
        return jsonify(service.invite(peer_id(sent())))

    @app.post("/api/playdates/home")
    def playdates_send_home():
        service.send_home(peer_id(sent()))
        return jsonify(ok=True)

    @app.post("/api/playdates/answer")
    def playdates_answer():
        data = sent()
        if not isinstance(data.get("yes"), bool):
            raise PlaydateError("yes: true or false", 422)
        return jsonify(service.answer(peer_id(data), data["yes"]))

    @app.post("/api/playdates/come-home")
    def playdates_come_home():
        service.come_home()
        return jsonify(ok=True)

    # -- another Matrix -------------------------------------------------------------------------------------------
    @app.post("/api/playdates/peer/join")
    def playdates_join():
        device = pairing.check(request.cookies.get(cookie)) or {}
        data = sent()
        peer = peer_id(data)
        if device.get("scope") != "matrix" or (device.get("peer") and device["peer"] != peer):
            raise PlaydateError("not this Matrix's link", 403)
        name = data.get("name") if isinstance(data.get("name"), str) else ""
        service.joined(peer, name, data.get("token"))
        pairing.restrict(device["id"], peer, f"Matrix: {name.strip()[:30]}" if name.strip() else "")
        return jsonify(ok=True)

    @app.post("/api/playdates/prove")
    def playdates_prove():
        return jsonify(service.prove(sent()))

    @app.get("/api/playdates/peer/hello")
    def peer_hello():
        caller()
        return jsonify(service.peer_hello())

    @app.post("/api/playdates/peer/invite")
    def peer_invite():
        return jsonify(service.peer_invite(caller(), sent()))

    @app.post("/api/playdates/peer/answer")
    def peer_answer():
        return jsonify(service.peer_answer(caller(), sent()))

    @app.post("/api/playdates/peer/beat")
    def peer_beat():
        return jsonify(service.peer_beat(caller()))

    @app.post("/api/playdates/peer/end")
    def peer_end():
        return jsonify(service.peer_end(caller(), sent()))

    @app.post("/api/playdates/peer/unlink")
    def peer_unlink():
        device = pairing.check(request.cookies.get(cookie)) or {}
        peer = clean_peer(device.get("peer"))
        if peer is not None:
            service.unlink(peer, tell=False)
        if device.get("id"):
            pairing.remove(device["id"])   # (one that never finished linking too)
        return jsonify(ok=True)
