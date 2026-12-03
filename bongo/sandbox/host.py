"""The child process an imported module runs in. Started by ``remote.py`` (through ``jail.spawn``); everything
here runs before the module's own code is loaded, and the module never sees the Matrix's files or network.

It answers, over stdin/stdout (``wire.py``):
    {"op": "describe"}                                  -> the module's name, settings and styles
    {"op": "create", "style", "settings", "ctx"}        -> {"h": handle}
    {"op": "render", "h", "now", "hand_over_at", "readings"?}   -> {"finished": bool, "busy": bool} + the frame's RGB bytes
    {"op": "press", "h", "name"}                                -> one of its real buttons, on the panel now (Style.press)
    {"op": "tick", "now", "settings", "panel", "refused", "area", "readings"?, "presses"?, "pages"?}
                                                                -> {"every", "status", "commands", "page"}: its background task
    {"op": "page", "settings", "panel", "area", "pages"}      -> {"status", "commands", "page"}: its page on the dashboard
    {"op": "close", "h"}  /  {"op": "bye"}
(A render's answer also carries "stay": bool, the screen's ``Style.stay``: something is live, keep the panel; and
"private": bool, its ``Style.private``: what it draws is for the panel only. "readings": the known kinds it may read,
``Context.reading``; "presses": its buttons' presses while off the panel. A pop-up's ``data`` goes in "ctx" as
"popup": ``Context.popup``. "area": the module area's size, the safe area and, if it asked, the Matrix's web address
(``Panel.size``, ``Panel.safe_area``, ``Panel.address``). "pages": what its pages on the dashboard did since the last
call, oldest first: [{"kind": "opened" | "closed" | "message", "sender": {"device", "name"}, "data"?}], handed to
``Background.page_opened`` / ``page_closed`` / ``page_message``; "page" in the answer: what it sent them, ``Page.send``.)
Direct access to hardware (``Background.hw``) goes from here straight to the hardware broker's socket, not over stdin:
``hardware_call``.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
import random
import socket
import sys
import traceback
from zoneinfo import ZoneInfo

from bongo.sandbox import wire

MOST_SCREENS = 24   # style instances kept at once; the oldest goes when another starts
MOST_PRESSES = 16   # presses passed to a background task at one tick
MOST_PAGE_EVENTS = 64   # page events handed to a background task in one call (the Matrix sends no more than this)


def _plain(value):
    """Settings and choices as JSON can carry them (tuples become lists)."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"{type(value).__name__} isn't a setting a Matrix can save")


def describe(module) -> dict:
    """What the Matrix needs to list the module, check its settings and show its form, without running it."""
    from bongo.module import Module

    if not isinstance(module, Module):
        raise TypeError("MODULE is not a bongo.module.Module")
    if module.overlays:
        raise ValueError("imported modules can't have overlays yet")
    background = getattr(module, "background", None)
    if background is not None:
        from bongo.module import Background
        if not (isinstance(background, type) and issubclass(background, Background)):
            raise TypeError("MODULE.background is not a bongo.module.Background class")
    if not module.styles and background is None:
        raise ValueError("MODULE has no styles")
    styles = {}
    for name, cls in module.styles.items():
        styles[str(name)] = {"defaults": _plain(cls.defaults), "choices": _plain(cls.choices), "limits": _plain(cls.limits),
                             "swatches": _plain(cls.swatches), "basic": _plain(cls.basic), "group": cls.group,
                             "fps": max(1, min(60, int(cls.fps))),
                             # only ever a pop-up (never offered for the playlist); for the panel only (bongo/popups.py)
                             "popup_only": getattr(cls, "popup_only", False) is True, "private": _private(cls),
                             "secrets": [str(n) for n in getattr(cls, "secrets", ())]}   # (never put in a backup)
    from bongo.schema import actions

    return {"id": module.id, "name": module.name, "description": module.description, "defaults": _plain(module.defaults),
            "notes": _plain(getattr(module, "notes", {})),   # (the line under a setting, Module.notes)
            "actions": actions(module.actions),
            "choices": _plain(module.choices), "limits": _plain(module.limits), "basic": _plain(module.basic),
            "item_fields": _plain(module.item_fields), "suggestions": _plain(module.suggestions),
            "choice_names": _plain(module.choice_names), "help": _plain(module.help), "styles": styles,
            "secrets": [str(n) for n in getattr(module, "secrets", ())],
            "background": None if background is None else {"every": _every(background.every)}}


WITHHELD = "(details withheld: a private look)"   # (the Matrix keeps such a look off the web: bongo/sandbox/remote.py)


def _private(style) -> bool:
    """A style's ``private``, never raising (a broken one counts as private: kept off the web)."""
    try:
        return bool(getattr(style, "private", False))
    except Exception:
        return True


def _withheld(module, op, msg: dict, error: BaseException, screens: dict) -> bool:
    """Whether what went wrong is about a private look (Style.private), so its words stay out of the log: a screen
    that says so, or, for one that failed while starting, its class, a pop-up (its ``data``), or what its setup had
    set on the instance before it raised."""
    if op in ("render", "act", "press"):
        return _private(screens.get(msg.get("h")))
    if op != "create":
        return False
    ctx = msg.get("ctx") if isinstance(msg.get("ctx"), dict) else {}
    if ctx.get("popup") is not None:
        return True                                  # (a pop-up's data: never in the log, whatever its look says)
    styles = getattr(module, "styles", {}) or {}
    cls = styles.get(msg.get("style")) if isinstance(msg.get("style"), str) else None
    if cls is not None and (_private(cls) or getattr(cls, "popup_only", False) is True):
        return True
    from bongo.module import Style
    tb = error.__traceback__
    while tb is not None:                            # the instance its setup was making, as far as it got
        made = tb.tb_frame.f_locals.get("self")
        if isinstance(made, Style) and _private(made):
            return True
        tb = tb.tb_next
    return False


def _every(value) -> float:
    """Seconds between a background task's ticks: 1 to 3600 (5 if it isn't a number)."""
    try:
        return max(1.0, min(3600.0, float(value)))
    except (TypeError, ValueError):
        return 5.0


SPEC: dict | None = None      # how this child was started (``main``)
SETTINGS: dict = {}           # the module's own settings, as last given (with a screen, or a tick)


def _failed(status: bytes, why: str) -> OSError:
    """The exception for one way of failing to reach the home-network address (gate.HOME_FAILS). Its words
    (``str(error)``) are exactly what the module's card says; ``errno`` is set too, for code that looks."""
    import errno
    kind, number = {b"403": (PermissionError, errno.EACCES),             # the Matrix won't dial it
                    b"429": (PermissionError, errno.EAGAIN),             # ...not now: too many tries
                    b"404": (socket.gaierror, None),                       # the name can't be found
                    b"502": (ConnectionRefusedError, errno.ECONNREFUSED),  # the device said no on that port
                    b"503": (OSError, errno.EHOSTUNREACH),                 # no route to it
                    b"504": (TimeoutError, errno.ETIMEDOUT)}.get(status, (ConnectionError, None))
    error = kind(why)
    if number is not None:
        error.errno = number
    return error


def home_connect(timeout: float = 5.0):
    """``bongo.module.home_connect``: a socket to the module's one home-network address. Through the gate, which
    dials the address in the module's settings and nothing else; the module never says where to."""
    if SPEC is None:
        raise PermissionError("only an imported module has a home-network address")
    if not SPEC.get("gate"):   # its owner unticked "Only allow the sites it lists": it has the Matrix's network
        host, port = SETTINGS.get("address"), SETTINGS.get("port")
        if not host or not port:
            raise PermissionError("no home-network address is set in its settings")
        return socket.create_connection((host, int(port)), timeout=timeout)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout + 2)                       # (the gate gives up at ``timeout`` and says so)
        s.connect(SPEC["gate"])
        s.sendall(f"BONGO {SPEC['id']}\nHOME / BONGO/1\r\nWait: {float(timeout):g}\r\n\r\n".encode())
        head = b""
        while not head.endswith(b"\r\n\r\n"):   # a byte at a time: what follows belongs to the far end
            part = s.recv(1)
            if not part or len(head) > 1024:
                raise ConnectionError("the Matrix closed the connection")
            head += part
        if head.split(b" ", 2)[1:2] != [b"200"]:
            why = b""
            while len(why) < 500 and (part := s.recv(500)):
                why += part
            raise _failed(head.split(b" ", 2)[1], why.decode("utf-8", "replace").strip() or "refused")
        s.settimeout(None)
        return s
    except BaseException:
        s.close()
        raise


# -- direct access to hardware (``bongo.module.Hardware``, hardware-scoping.md sections 4 and 6) ----------------------------
# Only from the module's background task: ``_Task`` opens the door around its calls (one thread serves the module,
# so a screen's render can never run while it is open). That door is a guard-rail, not enforcement: it lives in the
# module's own process, whose code could open it or reach the socket itself; the broker enforces (grants, limits, the
# 1 s deadline). The broker's socket is bound into the jail only for an
# installed module whose owner agreed to its direct access, and only while Hardware runs ("hardware" in the spec;
# "hardware_off" while it is off). Switching Hardware on or off restarts such a module's process (service.py), so the
# socket it has is always the one that is there.
# From the task's ``stop`` (step 9b's choice): one I2C call, with the usual 1 s deadline, so a sensor can be told to
# stop measuring or sleep (an SCD40 left measuring refuses the next "start"); inputs are not read from there.
HW_WAIT = 3.0                 # s for the broker's answer (it allows a call 1 s; the rest is the trip)
I2C_CALL = 1.0                # s a transaction may take (the broker holds it to this too)
STOP_CALLS = 1                # I2C calls from ``stop``, at most
_hw = {"open": False, "sock": None, "reader": None, "asked": 0, "stop_left": 0}


def _hw_refusal(op: str = "") -> tuple[str, str] | None:
    """Why a call can't be made at all, or None: (reason, words)."""
    trial = SPEC is not None and str(SPEC.get("id", "")).startswith("try-")   # (addons.TRIAL_PREFIX: the import's test screen)
    if SPEC is None or trial:
        return "preview", "not on a preview"
    if not _hw["open"] or (_hw["open"] == "stop" and op != "i2c"):
        return "screen", "only from a background task"
    if _hw["open"] == "stop" and _hw["stop_left"] <= 0:
        return "stop", "one I2C call from stop, at most"
    if _hw["open"] == "stop":
        _hw["stop_left"] -= 1                 # (counted here: a call refused below, Hardware off, counts too)
    if SPEC.get("hardware_off"):
        return "off", "hardware is off"
    if not SPEC.get("hardware"):
        return "refused", "refused"
    return None


def _hw_close() -> None:
    sock, _hw["sock"], _hw["reader"] = _hw["sock"], None, None
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


def _hw_connect() -> None:
    from bongo.hardware import wire as hw_wire
    from bongo.module import HardwareError
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(HW_WAIT)
        s.connect(SPEC["hardware"])
        _hw["sock"], _hw["reader"] = s, hw_wire.Reader(s.fileno(), hw_wire.MOST_MODULE * 4)
        hello = _hw_exchange({"op": "hello", "module": SPEC["id"]})
    except BaseException:
        _hw_close()
        raise
    if hello.get("ok") is not True:           # (not this module's to use, or too many connections)
        _hw_close()
        reason = hello.get("reason") if hello.get("reason") in hw_wire.REASONS else "refused"
        raise HardwareError(reason, hw_wire.REASONS[reason])


def _hw_exchange(msg: dict) -> dict:
    from bongo.hardware import wire as hw_wire
    _hw["asked"] = _hw["asked"] % (2 ** 31 - 2) + 1
    msg = {"id": _hw["asked"], **msg}
    _hw["sock"].sendall(hw_wire.encode(msg, hw_wire.MOST_MODULE))
    while True:
        reply = _hw["reader"].read(idle=HW_WAIT)
        if reply.get("id") == msg["id"]:         # (any other: a stale answer, dropped)
            return reply


def hardware_call(op: str, name: str, write: bytes = b"", read: int = 0) -> dict:
    """One request to the broker for the module's device ``name``: the reply (``value``, ``events`` or, for "i2c",
    ``data``: the ``read`` bytes read), or ``HardwareError``. Reconnects once if the connection it had has gone (the
    broker closes an idle one). ``write``/``read`` are checked by ``bongo.module.I2CDevice`` first."""
    from bongo.module import HardwareError
    if why := _hw_refusal(op):
        raise HardwareError(*why)
    from bongo.hardware import wire as hw_wire
    if not isinstance(name, str) or not hw_wire.NAME.fullmatch(name):   # (off the wire's rules: the broker would hang up)
        raise HardwareError("refused")
    if op == "i2c":
        if (not isinstance(write, bytes) or len(write) > hw_wire.MOST_WRITE or not isinstance(read, int)
                or isinstance(read, bool) or not 0 <= read <= hw_wire.MOST_READ or not (write or read)):
            raise HardwareError("refused")
        msg = {"op": "i2c", "dev": name, "write": write.hex(), "read": read, "timeout": I2C_CALL}
    else:
        msg = {"op": op, "pin": name}
    unavailable = HardwareError("unavailable", hw_wire.REASONS["unavailable"])
    reply = None
    for attempt in (0, 1):
        fresh = _hw["sock"] is None
        try:
            if fresh:
                _hw_connect()
            reply = _hw_exchange(msg)
            break
        except HardwareError:
            raise
        except TimeoutError:
            _hw_close()
            raise HardwareError("timed out") from None
        except (OSError, hw_wire.WireError):     # (gone, refused, or something off the wire's rules)
            _hw_close()
            if fresh or attempt:
                raise unavailable from None
    if reply.get("ok") is not True:
        reason = reply.get("reason") if reply.get("reason") in hw_wire.REASONS else "unavailable"
        raise HardwareError(reason, hw_wire.REASONS[reason])
    if op == "i2c":
        data = reply.get("data")
        if not isinstance(data, str) or len(data) != 2 * read or not hw_wire.HEX.fullmatch(data):
            raise unavailable                    # (not what was asked for: never handed on as if it were)
        return {"data": bytes.fromhex(data)}
    if op == "gpio_value":
        value = reply.get("value")
        return {"value": value if value in (0, 1) and not isinstance(value, bool) else 0}
    import time
    now = time.time()
    events = []
    for e in (reply.get("events") if isinstance(reply.get("events"), list) else [])[:64]:
        ago = e.get("ago") if isinstance(e, dict) else None
        if isinstance(ago, (int, float)) and not isinstance(ago, bool) and 0 <= ago <= 3600 and e.get("edge") in ("rising", "falling"):
            events.append({"edge": e["edge"], "at": now - ago})   # (a duration on the wire: each side has its own clock)
    return {"events": events}


def load(folder: str, module_id: str):
    """The folder's ``MODULE``, imported as a package of its own (``bongo_ext_<id>``)."""
    name = f"bongo_ext_{module_id}"
    spec = importlib.util.spec_from_file_location(name, os.path.join(folder, "__init__.py"), submodule_search_locations=[folder])
    if spec is None or spec.loader is None:
        raise ImportError("no __init__.py")
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    module = getattr(package, "MODULE", None)
    if module is None:
        raise ImportError("__init__.py has no MODULE")
    if module.id != module_id:
        raise ValueError(f"MODULE.id is {module.id!r} but bongo-module.json says {module_id!r}")
    return module


def context(info: dict):
    from bongo.module import Context, clean_readings

    global SETTINGS
    if isinstance(info.get("module_settings"), dict):
        SETTINGS = info["module_settings"]
    return Context(width=int(info.get("width", 64)), height=int(info.get("height", 32)),
                   tz=ZoneInfo(info["tz"]) if info.get("tz") else None, rng=random.Random(info.get("seed")),
                   home=info.get("home"), calendar=info.get("calendar"), preview=bool(info.get("preview")),
                   module_settings=dict(SETTINGS), readings=clean_readings(info.get("readings")),
                   popup=info["popup"] if isinstance(info.get("popup"), dict) else None)


class _Task:
    """The module's background task (``Module.background``), made at its first tick."""

    def __init__(self, module):
        self.module, self.task, self.panel, self.given = module, None, None, None

    def stop(self) -> None:
        """Its ``Background.stop``, once, if it was started (asks of the panel made there go nowhere). One I2C call
        may be made from it (``STOP_CALLS``), nothing else of its hardware."""
        task, self.task = self.task, None
        if task is not None:
            _hw["open"], _hw["stop_left"] = "stop", STOP_CALLS
            try:
                task.stop()
            finally:
                _hw["open"], _hw["stop_left"] = False, 0

    def _started(self, msg: dict):
        """The task, started (its first call) or told its settings changed, and its panel brought up to date."""
        global SETTINGS
        from bongo.module import Panel

        if self.module.background is None:
            raise ValueError("MODULE has no background task")
        settings = msg.get("settings") if isinstance(msg.get("settings"), dict) else {}
        changed, self.given = settings != self.given, settings   # (not SETTINGS: a screen may have been handed the new ones first)
        SETTINGS = settings
        if self.task is None:
            panel = Panel()
            _area(panel, msg.get("area"))
            panel.status = msg.get("panel")
            task = self.module.background(dict(settings), panel)
            task.start()
            self.task, self.panel = task, panel       # (only once it has started: one that fails is tried again)
        elif changed:
            self.task.settings = dict(settings)
            self.task.settings_changed()
        if "panel" in msg:
            self.panel.status = msg.get("panel")
        _area(self.panel, msg.get("area"))
        return self.task, self.panel

    def tick(self, msg: dict) -> dict:
        from bongo.module import clean_readings

        _hw["open"] = True                            # (its devices may be used from here: the background task only)
        task = panel = None
        try:
            try:
                task, panel = self._started(msg)
                panel.refused = list(msg.get("refused") or [])
                task._readings = clean_readings(msg.get("readings"))
                now = dt.datetime.fromisoformat(msg["now"])
                presses = msg.get("presses") if isinstance(msg.get("presses"), list) else []
                for name in presses[:MOST_PRESSES]:   # (its buttons, pressed while none of its screens was on the panel)
                    if isinstance(name, str):
                        task.press(name)
                _pages(task, msg.get("pages"))
                task.tick(now)
            finally:
                asked, sent = _taken(task, panel)   # what it asked for before failing still counts for nothing
        finally:
            _hw["open"] = False
        status = getattr(task, "_status", None)
        return {"ok": True, "every": _every(task.every), "status": status if isinstance(status, dict) else None,
                "commands": _plain(asked), "page": sent}

    def page(self, msg: dict) -> dict:
        """What its pages on the dashboard did (``Background.page_opened`` / ``page_closed`` / ``page_message``), between
        ticks. Its devices may be used from here too: it is the background task."""
        _hw["open"] = True
        task = panel = None
        try:
            try:
                task, panel = self._started(msg)
                _pages(task, msg.get("pages"))
            finally:
                asked, sent = _taken(task, panel)
        finally:
            _hw["open"] = False
        status = getattr(task, "_status", None)
        return {"ok": True, "status": status if isinstance(status, dict) else None, "commands": _plain(asked), "page": sent}


def _area(panel, area) -> None:
    """The module area's size, the safe area and (if it asked) the Matrix's web address, as the Matrix gave them."""
    if not isinstance(area, dict):
        return
    size = area.get("size")
    if (isinstance(size, list) and len(size) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 4096 for v in size)):
        panel.size = (size[0], size[1])
    if isinstance(area.get("safe_area"), dict):
        panel.safe_area = {k: v for k, v in area["safe_area"].items()
                           if k in ("top", "right", "bottom", "left", "panel_width", "panel_height")
                           and isinstance(v, int) and not isinstance(v, bool)}
    address = area.get("address")
    panel.address = address if isinstance(address, str) and len(address) <= 253 else ""


def _pages(task, events) -> None:
    """Its pages' events, in order, to its hooks. One that raises is printed (the Matrix's log) and the rest go on."""
    if not isinstance(events, list):
        return
    for event in events[:MOST_PAGE_EVENTS]:
        if not isinstance(event, dict) or not isinstance(event.get("sender"), dict):
            continue
        sender = {"device": str(event["sender"].get("device", "")), "name": str(event["sender"].get("name", ""))}
        kind = event.get("kind")
        try:
            if kind == "opened":
                task.page_opened(sender)
            elif kind == "closed":
                task.page_closed(sender)
            elif kind == "message":
                task.page_message(sender, event.get("data"))
        except Exception:  # noqa: BLE001 - one bad message from a page must not stop the others, nor the tick
            traceback.print_exc(file=sys.stderr)


def _taken(task, panel) -> tuple[list, list]:
    """What the task asked of the panel and sent to its pages in this call (both emptied for the next)."""
    asked, sent = [], []
    if panel is not None:
        asked, panel._asked = panel._asked, []
    page = getattr(task, "page", None)
    out = getattr(page, "_out", None)
    if isinstance(out, list):
        import json
        for m in out[:64]:
            try:   # (only what crosses as JSON: whatever was put there round ``Page.send``)
                sent.append(json.loads(json.dumps(m, allow_nan=False)) if isinstance(m, dict) else None)
            except (TypeError, ValueError, RecursionError):
                pass
        sent, page._out = [m for m in sent if m is not None], []
    return asked, sent


class _Numbered:
    """Each answer carries its request's number, so the Matrix can tell it's the answer to that request."""

    def __init__(self, out, n):
        self.out, self.n = out, n

    def send(self, header, body=None):
        wire.send(self.out, {**header, "n": self.n}, body)


def serve(module, stdin, out) -> None:
    screens: dict[int, object] = {}
    zones: dict[int, ZoneInfo | None] = {}
    count = 0
    task = _Task(module)
    while True:
        try:
            msg, _ = wire.recv(stdin)
        except wire.WireError:
            return
        op = msg.get("op")
        n = msg.get("n")
        stdout = _Numbered(out, n)
        try:
            if op == "bye":
                return
            if op == "describe":
                stdout.send({"ok": True, "module": describe(module)})
            elif op == "create":
                ctx = context(msg.get("ctx") or {})
                style = module.create(msg.get("style"), msg.get("settings") or {}, ctx)
                count += 1
                screens[count], zones[count] = style, ctx.tz
                while len(screens) > MOST_SCREENS:
                    oldest = next(iter(screens))
                    screens.pop(oldest), zones.pop(oldest)
                stdout.send({"ok": True, "h": count, "fps": style.fps, "private": _private(style)})   # (as setup left it)
            elif op == "render":
                style = screens[msg["h"]]
                now = dt.datetime.fromisoformat(msg["now"])
                if zones[msg["h"]] and now.tzinfo:
                    now = now.astimezone(zones[msg["h"]])
                ends = msg.get("hand_over_at")
                style.hand_over_at = float(ends) if isinstance(ends, (int, float)) and not isinstance(ends, bool) else None
                if "readings" in msg:                # (the known kinds it may read now: Context.reading)
                    from bongo.module import clean_readings
                    style.ctx.readings = clean_readings(msg["readings"])
                img = style.render(now)
                if img.size != (style.ctx.width, style.ctx.height):
                    raise ValueError(f"render gave a {img.size[0]}x{img.size[1]} frame, not {style.ctx.width}x{style.ctx.height}")
                try:
                    busy = bool(style.busy)
                except Exception:           # a broken ``busy`` just means the screen can hand over
                    busy = False
                try:
                    stay = bool(getattr(style, "stay", False))   # (Style.stay: something is live, keep the panel)
                except Exception:
                    stay = False
                stdout.send({"ok": True, "finished": bool(style.finished), "busy": busy, "stay": stay, "private": _private(style)},
                            img.convert("RGB").tobytes())
            elif op == "act":
                if msg.get("name") in module.actions:
                    screens[msg["h"]].act(msg["name"])
                stdout.send({"ok": True})
            elif op == "press":                      # one of its real buttons (the Matrix sends only its own names)
                if isinstance(msg.get("name"), str):
                    screens[msg["h"]].press(msg["name"])
                stdout.send({"ok": True})
            elif op == "tick":
                stdout.send(task.tick(msg))
            elif op == "page":
                stdout.send(task.page(msg))
            elif op == "stop":
                task.stop()
                stdout.send({"ok": True})
            elif op == "close":
                screens.pop(msg.get("h"), None), zones.pop(msg.get("h"), None)
                stdout.send({"ok": True})
            else:
                stdout.send({"ok": False, "error": f"unknown request {op!r}"})
        except Exception as error:  # noqa: BLE001 - the module's mistake goes back to the Matrix, which logs it
            if _withheld(module, op, msg, error, screens):
                # a private look (Style.private): its words may be in the error, so only the kind of error is said
                print(f"{type(error).__name__} in a private look (details withheld)", file=sys.stderr)
                stdout.send({"ok": False, "error": f"{type(error).__name__} {WITHHELD}"})
                continue
            traceback.print_exc(file=sys.stderr)
            stdout.send({"ok": False, "error": f"{type(error).__name__}: {error}"[:500]})


def main() -> None:
    global SPEC
    # The wire keeps the real stdout; anything the module prints goes to stderr (the Matrix's log).
    wire_out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    stdin = sys.stdin.buffer
    spec, _ = wire.recv(stdin)
    from bongo.sandbox import jail
    SPEC = spec

    try:
        jail.enter(spec)                       # its own user, files and network: before any of its code runs
        module = load(spec["dir"], spec.get("module_id", spec["id"]))
        wire.send(wire_out, {"ok": True, "module": describe(module), "enforced": jail.ENFORCED})
    except Exception as error:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        wire.send(wire_out, {"ok": False, "error": f"{type(error).__name__}: {error}"[:500]})
        return
    serve(module, stdin, wire_out)


if __name__ == "__main__":
    main()
