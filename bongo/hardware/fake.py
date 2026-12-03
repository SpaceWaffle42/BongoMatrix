"""The fake bus and the fake GPIO chip (design: hardware-scoping.md, section 7): the only test rig, for CI, previews and
authors' own tests. They have the same methods as ``i2c.Bus`` and ``gpio.Chip``, so the helper and its worker run the
same code on them.

A fake is described in JSON (the display reads it from the file named by ``BONGO_HARDWARE_FAKE``)::

    {"i2c": {"0x44": {"regs": {"0x00": 12, "0x01": 34}},            # a register map: a write's first byte sets the
             "0x62": {"replies": {"ec05": "01f4..."}}},              # pointer, the rest are written from there on;
     "uu": ["0x1a"],                                                 # a read reads from the pointer on. "replies":
     "stuck": false,                                                 # a command chip (the bytes written -> the answer)
     "hang": {"0x62": 5.0},                                           # an address that holds the bus for that long
     "gpio": {"lines": 54, "values": {"19": 1}},
     "crash": false}                                                  # the helper ends as soon as it starts (crash-loop)

Addresses not listed answer nothing. "uu" ones are owned by a kernel driver. "stuck": every address errors (as a bus
with SDA held low would).
"""
from __future__ import annotations

import errno
import json
import os
import time

from bongo.hardware import gpio, rules


def load(path: str | None) -> dict | None:
    """The fake described in ``path`` (None if there is none or it can't be read: no fake)."""
    if not path:
        return None
    try:
        with open(path) as f:
            spec = json.load(f)
    except (OSError, ValueError):
        return None
    return spec if isinstance(spec, dict) else None


def _address(text) -> int | None:
    try:
        return rules.parse_address(text)
    except ValueError:
        return None


class FakeBus:
    def __init__(self, spec: dict | None):
        spec = spec or {}
        self.devices = {}
        for key, device in (spec.get("i2c") or {}).items():
            address = _address(key)
            if address is None or not isinstance(device, dict):
                continue
            regs = {}
            for reg, value in (device.get("regs") or {}).items():
                regs[(int(reg, 0) if isinstance(reg, str) else int(reg)) & 0xFF] = int(value) & 0xFF
            replies = {str(k).lower(): bytes.fromhex(str(v)) for k, v in (device.get("replies") or {}).items()}
            self.devices[address] = {"regs": regs, "replies": replies, "pointer": 0, "last": b""}
        self.uu = {a for a in (_address(x) for x in spec.get("uu") or ()) if a is not None}
        self.stuck = spec.get("stuck") is True
        self.hang = {a: float(v) for k, v in (spec.get("hang") or {}).items() if (a := _address(k)) is not None}
        self.log: list = []                                # every transaction: (address, written, read count)

    def transfer(self, address: int, write: bytes = b"", read: int = 0) -> bytes:
        from bongo.hardware import i2c
        i2c.build(address, write, read)                    # (the same checks as the real one)
        self.log.append((address, bytes(write), read))
        if address in self.hang:
            time.sleep(self.hang[address])
        if self.stuck:
            raise OSError(errno.EIO, "")
        device = self.devices.get(address)
        if device is None or address in self.uu:
            raise OSError(errno.EREMOTEIO, "")
        if write:
            if write.hex() in device["replies"]:
                device["last"] = device["replies"][write.hex()]
            else:
                device["last"] = b""
                device["pointer"] = write[0]
                for k, b in enumerate(write[1:]):
                    device["regs"][(write[0] + k) & 0xFF] = b
        if not read:
            return b""
        if device["last"]:
            out = (device["last"] + b"\0" * read)[:read]
            return out
        p = device["pointer"]
        out = bytes(device["regs"].get((p + k) & 0xFF, 0) for k in range(read))
        device["pointer"] = (p + read) & 0xFF
        return out

    def probe(self, address: int) -> bool:
        try:
            self.transfer(address, b"", 1)
            return True
        except OSError as error:
            if error.errno in (errno.ENXIO, errno.EREMOTEIO):
                return False
            raise

    def owned(self, address: int) -> bool:
        if self.stuck:
            return False
        return address in self.uu

    def close(self):
        pass


class FakeLine(gpio.Line):
    """A line of the fake chip: a pipe stands in for the kernel's event file (so ``select`` works on it)."""

    def __init__(self, chip: "FakeChip", offset: int, pull: str, edges: str):
        r, w = os.pipe()
        os.set_blocking(r, False)
        super().__init__(r, offset, None)
        self.chip, self.write_fd, self.pull, self.edges = chip, w, pull, edges

    def value(self) -> int:
        return self.chip.values.get(self.offset, 1 if self.pull == "up" else 0)

    def close(self):
        super().close()
        if self.chip.requested.get(self.offset) is self:
            del self.chip.requested[self.offset]
        try:
            os.close(self.write_fd)
        except OSError:
            pass


class FakeChip:
    def __init__(self, spec: dict | None):
        spec = (spec or {}).get("gpio") or {}
        self.lines = int(spec.get("lines", 54))
        self.values = {int(k): int(v) & 1 for k, v in (spec.get("values") or {}).items()}
        self.requested: dict = {}
        self.seqno = 0

    def info(self) -> dict:
        return {"name": "gpiochip0", "label": "fake", "lines": self.lines}

    def request(self, offset: int, pull: str = "up", edges: str = "both", debounce_us: int = gpio.DEBOUNCE_US):
        gpio.pack_request(offset, gpio.input_flags(pull, edges), debounce_us)   # (the same checks as the real one)
        if not 0 <= offset < self.lines:
            raise OSError(errno.EINVAL, "")
        if offset in self.requested:
            raise OSError(errno.EBUSY, "")
        line = self.requested[offset] = FakeLine(self, offset, pull, edges)
        return line

    def inject(self, offset: int, edge: str, ns: int | None = None) -> bool:
        """An edge on a line, as the kernel would report it (False if the line isn't requested or doesn't want it)."""
        line = self.requested.get(offset)
        if line is None or (line.edges != "both" and line.edges != edge):
            return False
        self.values[offset] = 1 if edge == "rising" else 0
        self.seqno += 1
        data = gpio.EVENT.pack(time.monotonic_ns() if ns is None else ns,
                               gpio.EVENT_RISING if edge == "rising" else gpio.EVENT_FALLING, offset, self.seqno, self.seqno,
                               0, 0, 0, 0, 0, 0)
        try:
            os.write(line.write_fd, data)
        except OSError:
            return False
        return True

    def close(self):
        for line in list(self.requested.values()):
            line.close()
        self.requested.clear()
