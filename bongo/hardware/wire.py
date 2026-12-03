"""The strict wire for hardware (design: hardware-scoping.md, section 4): between a module's child and the broker (in the
display), and between the broker and the jailed hardware helper (and the helper and its I2C worker).

Every message is a 4-byte length and a JSON object, and is checked against a fixed schema for its ``op``: unknown ops,
unknown or missing fields and values of the wrong kind or size are refused (``WireError``), never guessed at. Sizes
are capped, reads have deadlines, requests carry an ``id`` (a reply whose id isn't the one awaited is dropped as
stale), times travel as durations (each side keeps its own monotonic clock), and kernel errors are turned into a fixed
set of reasons (``REASONS``), never the kernel's own words.

Pure: no device, no Bongo import. Imported only while Settings > Device > Hardware is on.
"""
from __future__ import annotations

import errno
import json
import os
import re
import select
import struct
import time

MOST_MODULE = 1024             # bytes of one message from a module (an I2C request is far smaller)
MOST_HELPER = 64 * 1024        # bytes of one message between the broker and the helper (configure, a scan's result)
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")   # a module's own name for a device ("co2", "door"), as the manifest allows
MODULE_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
HEX = re.compile(r"(?:[0-9a-f]{2})*")
MOST_WRITE, MOST_READ = 32, 64  # bytes per transaction (the limits table)
MOST_CALL = 1.0                 # s for one call, at most
EDGES = ("rising", "falling")
SENSOR_DRIVERS = ("sht3x", "sht4x", "aht20", "bme280", "bh1750")   # (rules.DRIVERS: the known kinds' drivers)
KINDS = ("temperature", "humidity", "pressure", "light")
MOST_SENSORS = 8


class WireError(Exception):
    """A message that breaks the wire's rules (the connection that sent it is closed)."""


# -- the reasons a request can fail: a fixed set, shown to modules as text ------------------------------------------------
REASONS = {
    "refused": "refused",                                  # not granted to this module, or not allowed at all
    "busy": "the bus is busy",                             # the I2C worker is wedged or restarting; the global budget
    "timed out": "timed out",
    "no answer": "no answer",                              # nothing acknowledged at that address
    "unavailable": "hardware unavailable",                 # the helper isn't running, or the device isn't there
    "off": "hardware is off",
    "too fast": "too many requests",                       # its rate or its share of bus time
    "too big": "too big",                                  # over 32 bytes written or 64 read
    "too noisy": "too noisy",                              # a pin muted for firing too often
    "paused": "paused for 30 minutes: it kept the bus busy",
    "one at a time": "one request at a time",
    "bad data": "the sensor's answer didn't check out",    # a reading whose CRC or chip id was wrong
}


def reason_for_errno(number) -> str:
    """A kernel error number as one of ``REASONS`` (never the kernel's own message)."""
    if number in (errno.ENXIO, errno.EREMOTEIO):           # (a NACK: bcm2835 says EREMOTEIO, others ENXIO)
        return "no answer"
    if number == errno.ETIMEDOUT:
        return "timed out"
    if number in (errno.EBUSY, errno.EAGAIN):
        return "busy"
    if number in (errno.EINVAL, errno.EOPNOTSUPP, errno.EPERM):
        return "refused"
    return "unavailable"                                 # EIO, EACCES, ENODEV, ENOENT, anything else


def failure(request_id, reason: str) -> dict:
    if reason not in REASONS:
        reason = "unavailable"
    return {"id": request_id, "ok": False, "reason": reason}


# -- field checks -------------------------------------------------------------------------------------------------------
def _int(lo, hi):
    def check(v):
        return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi
    return check


def _num(lo, hi):
    def check(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi and v == v
    return check


def _hex(most_bytes):
    def check(v):
        return isinstance(v, str) and len(v) <= 2 * most_bytes and HEX.fullmatch(v) is not None
    return check


def _match(pattern):
    return lambda v: isinstance(v, str) and pattern.fullmatch(v) is not None


def _one_of(*values):
    return lambda v: isinstance(v, str) and v in values


def _bool(v):
    return isinstance(v, bool)


def _list_of(check, most):
    return lambda v: isinstance(v, list) and len(v) <= most and all(check(x) for x in v)


def _dict(v):
    return isinstance(v, dict)


ID = _int(0, 2 ** 31 - 1)
PIN = _int(0, 63)
ADDRESS = _int(0, 0x7F)
PULL = _one_of("up", "down", "none")
EDGE_SET = _one_of("both", "rising", "falling")
DURATION = _num(0, 3600)


def _grant(v):
    if not isinstance(v, dict):
        return False
    kind = v.get("kind")
    base = {"owner": _match(MODULE_ID), "name": _match(NAME), "kind": _one_of("gpio_in", "button", "i2c")}
    if kind == "i2c":
        fields = {**base, "address": ADDRESS}
    else:
        fields = {**base, "pin": PIN, "pull": PULL, "edges": EDGE_SET}
    return set(v) == set(fields) and all(check(v[k]) for k, check in fields.items())


def _sensor(v):
    """A shared sensor the owner set up (a known kind): {"id", "driver", "address"}."""
    fields = {"id": _match(NAME), "driver": _one_of(*SENSOR_DRIVERS), "address": ADDRESS}
    return isinstance(v, dict) and set(v) == set(fields) and all(check(v[k]) for k, check in fields.items())


def _readings(v):
    """The helper's readings: {sensor id: {"ok", "values": {kind: number}, "reason"?}}."""
    def one(r):
        return (isinstance(r, dict) and set(r) <= {"ok", "values", "reason"} and {"ok", "values"} <= set(r)
                and _bool(r["ok"]) and isinstance(r["values"], dict) and set(r["values"]) <= set(KINDS)
                and all(_num(-1e6, 1e7)(x) for x in r["values"].values()) and r.get("reason", "refused") in REASONS)
    return isinstance(v, dict) and len(v) <= MOST_SENSORS and all(_match(NAME)(k) and one(r) for k, r in v.items())


# Each schema: {field: check}; every field is required and no other is allowed.
MODULE_OPS = {                       # a module's child -> the broker
    "hello": {"id": ID, "op": None, "module": _match(MODULE_ID)},
    "i2c": {"id": ID, "op": None, "dev": _match(NAME), "write": _hex(4 * MOST_WRITE), "read": _int(0, 4 * MOST_READ),
            "timeout": _num(0, 60)},
    "gpio_value": {"id": ID, "op": None, "pin": _match(NAME)},
    "gpio_events": {"id": ID, "op": None, "pin": _match(NAME)},
}
BROKER_OPS = {                       # the broker -> the helper
    "configure": {"id": ID, "op": None, "panel": _dict, "spi": _one_of("off", "on", "unknown"),
                  "grants": _list_of(_grant, 256), "sensors": _list_of(_sensor, MOST_SENSORS)},
    "i2c": {"id": ID, "op": None, "owner": _match(MODULE_ID), "address": ADDRESS, "write": _hex(MOST_WRITE),
            "read": _int(0, MOST_READ), "timeout": _num(0.001, MOST_CALL)},
    "gpio_value": {"id": ID, "op": None, "owner": _match(MODULE_ID), "pin": PIN},
    "readings": {"id": ID, "op": None},
    "scan": {"id": ID, "op": None},
    "probe": {"id": ID, "op": None, "address": ADDRESS, "times": _int(1, 50)},
    "stats": {"id": ID, "op": None},
    "fake_edge": {"id": ID, "op": None, "pin": PIN, "edge": _one_of(*EDGES)},   # (only with the fake chip)
}
HELPER_PUSHES = {                    # the helper -> the broker, unasked
    "ready": {"op": None, "i2c": _bool, "gpio": _bool, "reason": lambda v: isinstance(v, str) and len(v) <= 300},
    "edge": {"op": None, "pin": PIN, "edge": _one_of(*EDGES), "ago": DURATION},
    "press": {"op": None, "pin": PIN},                                # a button's short press, debounced (level 1)
    "noisy": {"op": None, "pin": PIN, "for": DURATION},
    "health": {"op": None, "bus": _one_of("ok", "stuck")},
}
WORKER_OPS = {                       # the helper -> its I2C worker
    "i2c": {"id": ID, "op": None, "address": ADDRESS, "write": _hex(MOST_WRITE), "read": _int(0, MOST_READ)},
    "scan": {"id": ID, "op": None, "addresses": _list_of(ADDRESS, 128)},
    "owned": {"id": ID, "op": None, "addresses": _list_of(ADDRESS, 128)},
}
REPLY = {                            # any reply: {"id", "ok"} and, by what was asked, some of these
    "id": ID, "ok": _bool, "reason": _one_of(*REASONS), "data": _hex(4096), "value": _int(0, 1),
    "took": DURATION, "events": _list_of(lambda e: isinstance(e, dict) and set(e) == {"edge", "ago"}
                                         and e["edge"] in EDGES and DURATION(e["ago"]), 64 * 8),
    "found": _list_of(lambda f: isinstance(f, dict) and set(f) <= {"address", "state"} and ADDRESS(f.get("address"))
                      and f.get("state") in ("found", "uu", "error"), 128),
    "owned": _list_of(ADDRESS, 128),
    "active": _list_of(lambda g: isinstance(g, dict) and _match(MODULE_ID)(g.get("owner")) and _match(NAME)(g.get("name")), 256),
    "refused": _list_of(lambda g: isinstance(g, dict) and set(g) == {"owner", "name", "reason"} and _match(MODULE_ID)(g["owner"])
                        and _match(NAME)(g["name"]) and isinstance(g["reason"], str) and len(g["reason"]) <= 200, 256),
    "readings": _readings,
    "sensors_refused": _list_of(lambda r: isinstance(r, dict) and set(r) == {"id", "reason"} and _match(NAME)(r["id"])
                                and isinstance(r["reason"], str) and len(r["reason"]) <= 200, MOST_SENSORS),
    "stats": lambda v: isinstance(v, dict) and len(v) <= 32 and all(isinstance(k, str) and _num(-1, 1e12)(x) for k, x in v.items()),
    "times": _list_of(DURATION, 50),
}


def check(msg, schemas: dict) -> dict:
    """``msg`` if it is exactly one of ``schemas`` (by its "op"); WireError otherwise."""
    if not isinstance(msg, dict):
        raise WireError("not a message")
    schema = schemas.get(msg.get("op")) if isinstance(msg.get("op"), str) else None
    if schema is None:
        raise WireError("unknown op")
    if set(msg) != set(schema):
        raise WireError("wrong fields")
    for key, ok in schema.items():
        if ok is not None and not ok(msg[key]):
            raise WireError(f"bad {key}")
    return msg


def check_reply(msg) -> dict:
    """A reply from the helper or the worker: an id, ok, and only known fields of the right kind."""
    if not isinstance(msg, dict) or "id" not in msg or "ok" not in msg or "op" in msg:
        raise WireError("not a reply")
    for key, value in msg.items():
        ok = REPLY.get(key)
        if ok is None or not ok(value):
            raise WireError(f"bad {key}")
    if msg["ok"] is False and "reason" not in msg:
        raise WireError("a failure with no reason")
    return msg


def clean_readings(msg) -> dict:
    """A reply's "readings" with any sensor's entry that breaks the schema made a failure ("bad data"), so one bad
    reading is that sensor's alone and never stops the helper (the reply is then checked as usual)."""
    if not isinstance(msg, dict) or "readings" not in msg:
        return msg
    got = msg["readings"]
    if not isinstance(got, dict) or len(got) > MOST_SENSORS:
        return {**msg, "readings": {}}
    fixed = {k: (r if _readings({k: r}) else {"ok": False, "values": {}, "reason": "bad data"})
             for k, r in got.items() if _match(NAME)(k)}
    return {**msg, "readings": fixed}


def check_push(msg) -> dict:
    return check(msg, HELPER_PUSHES)


# -- framing ------------------------------------------------------------------------------------------------------------
def encode(msg: dict, most: int) -> bytes:
    data = json.dumps(msg, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > most:
        raise WireError("message too big")
    return struct.pack(">I", len(data)) + data


class Reader:
    """Reads whole messages from a file descriptor (a pipe or a socket), each within a deadline once it has begun.
    ``idle``: how long to wait for a message to begin (None: for ever)."""

    def __init__(self, fd: int, most: int):
        self.fd, self.most = fd, most

    def _exactly(self, n: int, deadline: float | None) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                raise TimeoutError("too slow")
            ready, _, _ = select.select([self.fd], [], [], left)
            if not ready:
                raise TimeoutError("too slow")
            part = os.read(self.fd, n - len(buf))
            if not part:
                raise WireError("the other side closed")
            buf += part
        return bytes(buf)

    def read(self, idle: float | None = None, within: float = 2.0) -> dict:
        start = None if idle is None else time.monotonic() + idle
        head = self._exactly(1, start)
        head += self._exactly(3, time.monotonic() + within)
        (size,) = struct.unpack(">I", head)
        if size > self.most:
            raise WireError("message too big")
        body = self._exactly(size, time.monotonic() + within)
        try:
            msg = json.loads(body)
        except (ValueError, RecursionError):
            raise WireError("not a message") from None
        if not isinstance(msg, dict):
            raise WireError("not a message")
        return msg


def write_all(fd: int, data: bytes, within: float = 2.0) -> None:
    """Write all of ``data`` within ``within`` seconds (a reader that stops reading can't hold the writer)."""
    deadline = time.monotonic() + within
    view = memoryview(data)
    while view:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("too slow")
        _, ready, _ = select.select([], [fd], [], left)
        if not ready:
            raise TimeoutError("too slow")
        n = os.write(fd, view[:4096])            # (no more than select says fits: a write never blocks)
        view = view[n:]
