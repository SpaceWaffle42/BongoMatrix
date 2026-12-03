"""A small pure-Python reader of the kernel's GPIO character device (``/dev/gpiochipN``, the v2 ``ioctl``s of
linux/gpio.h): input lines with a pull, edge events and debounce. Never an output: a request that would set a pin as
an output can't be built here. No ``gpiod``, no ``/dev/gpiomem``, no ``/sys/class/gpio`` (design: hardware-scoping.md,
section 4 and Appendix C). Unverified on hardware: the layouts below follow linux/gpio.h, and the tests pin their
sizes and fields.

Used only inside the hardware helper, while Settings > Device > Hardware is on.
"""
from __future__ import annotations

import errno
import os
import struct

# -- linux/gpio.h (uapi), the v2 ABI ------------------------------------------------------------------------------------
LINES_MAX = 64
ATTRS_MAX = 10
FLAG_USED, FLAG_ACTIVE_LOW, FLAG_INPUT, FLAG_OUTPUT = 1 << 0, 1 << 1, 1 << 2, 1 << 3
FLAG_EDGE_RISING, FLAG_EDGE_FALLING = 1 << 4, 1 << 5
FLAG_OPEN_DRAIN, FLAG_OPEN_SOURCE = 1 << 6, 1 << 7
FLAG_BIAS_PULL_UP, FLAG_BIAS_PULL_DOWN, FLAG_BIAS_DISABLED = 1 << 8, 1 << 9, 1 << 10
ATTR_FLAGS, ATTR_OUTPUT_VALUES, ATTR_DEBOUNCE = 1, 2, 3
EVENT_RISING, EVENT_FALLING = 1, 2
NEVER = FLAG_OUTPUT | FLAG_OPEN_DRAIN | FLAG_OPEN_SOURCE   # (no output of any kind, ever)

CHIPINFO = struct.Struct("=32s32sI")                      # struct gpiochip_info: 68 bytes
ATTRIBUTE = struct.Struct("=IIQ")                         # struct gpio_v2_line_attribute: id, padding, union (8)
CONFIG_ATTRIBUTE_SIZE = ATTRIBUTE.size + 8                # ...+ mask: struct gpio_v2_line_config_attribute, 24
CONFIG_SIZE = 8 + 4 + 5 * 4 + ATTRS_MAX * CONFIG_ATTRIBUTE_SIZE    # struct gpio_v2_line_config: 272
REQUEST_SIZE = LINES_MAX * 4 + 32 + CONFIG_SIZE + 4 + 4 + 5 * 4 + 4   # struct gpio_v2_line_request: 592
REQUEST_FD_AT = REQUEST_SIZE - 4
VALUES = struct.Struct("=QQ")                             # struct gpio_v2_line_values: bits, mask
EVENT = struct.Struct("=QIIII6I")                         # struct gpio_v2_line_event: 48 bytes


def _ioc(direction: int, number: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (0xB4 << 8) | number


GET_CHIPINFO = _ioc(2, 0x01, CHIPINFO.size)               # _IOR(0xB4, 0x01, struct gpiochip_info)
GET_LINE = _ioc(3, 0x07, REQUEST_SIZE)                    # _IOWR(0xB4, 0x07, struct gpio_v2_line_request)
GET_VALUES = _ioc(3, 0x0E, VALUES.size)                   # _IOWR(0xB4, 0x0E, struct gpio_v2_line_values)

DEBOUNCE_US = 5000                                        # at least 5 ms (the limits table)
EVENT_BUFFER = 64                                         # events the kernel keeps per line (64 kept per pin)
CONSUMER = b"bongo-hardware"


def input_flags(pull: str = "up", edges: str = "both") -> int:
    """The flags of an input line: never an output, whatever is asked."""
    if edges not in ("both", "rising", "falling") or pull not in ("up", "down", "none"):
        raise ValueError("not a pull or edges an input may have")
    flags = FLAG_INPUT
    flags |= {"both": FLAG_EDGE_RISING | FLAG_EDGE_FALLING, "rising": FLAG_EDGE_RISING,
              "falling": FLAG_EDGE_FALLING}[edges]
    flags |= {"up": FLAG_BIAS_PULL_UP, "down": FLAG_BIAS_PULL_DOWN, "none": FLAG_BIAS_DISABLED}[pull]
    return flags


def pack_request(offset: int, flags: int, debounce_us: int = DEBOUNCE_US, consumer: bytes = CONSUMER) -> bytearray:
    """struct gpio_v2_line_request for one input line. ValueError for anything that isn't a plain input."""
    if flags & NEVER or not flags & FLAG_INPUT:
        raise ValueError("only input lines are ever requested")
    if not isinstance(offset, int) or not 0 <= offset < 1024:
        raise ValueError("not a line")
    buf = bytearray(REQUEST_SIZE)
    struct.pack_into("=I", buf, 0, offset)                       # offsets[0]
    buf[LINES_MAX * 4:LINES_MAX * 4 + 32] = consumer[:31].ljust(32, b"\0")
    at = LINES_MAX * 4 + 32                                     # the config
    attrs = []
    if debounce_us:
        attrs.append(struct.pack("=III", ATTR_DEBOUNCE, 0, max(DEBOUNCE_US, int(debounce_us))) + b"\0" * 4
                     + struct.pack("=Q", 1))                    # the u32 at the union's start, then the mask (line 0)
    struct.pack_into("=QI", buf, at, flags, len(attrs))
    for k, attr in enumerate(attrs):
        start = at + 32 + k * CONFIG_ATTRIBUTE_SIZE
        buf[start:start + CONFIG_ATTRIBUTE_SIZE] = attr
    after = at + CONFIG_SIZE
    struct.pack_into("=II", buf, after, 1, EVENT_BUFFER)          # num_lines, event_buffer_size
    return buf


def unpack_event(data: bytes) -> dict:
    """One struct gpio_v2_line_event: {"edge", "ns" (CLOCK_MONOTONIC), "offset", "seqno"}."""
    ns, kind, offset, seqno, line_seqno, *_ = EVENT.unpack(data)
    return {"edge": "rising" if kind == EVENT_RISING else "falling", "ns": ns, "offset": offset, "seqno": line_seqno}


class Line:
    """One requested input line: its own file (for ``select``), its value and its edges."""

    def __init__(self, fd: int, offset: int, ioctl):
        self.fd, self.offset, self._ioctl = fd, offset, ioctl

    def fileno(self) -> int:
        return self.fd

    def value(self) -> int:
        buf = bytearray(VALUES.pack(0, 1))
        self._ioctl(self.fd, GET_VALUES, buf)
        return VALUES.unpack(buf)[0] & 1

    def events(self) -> list:
        """The edges waiting (non-blocking: [] if none)."""
        out = []
        while True:
            try:
                data = os.read(self.fd, EVENT.size * 16)
            except BlockingIOError:
                return out
            except OSError as error:
                if error.errno == errno.EAGAIN:
                    return out
                raise
            if not data:
                return out
            for at in range(0, len(data) - EVENT.size + 1, EVENT.size):
                out.append(unpack_event(data[at:at + EVENT.size]))
            if len(data) < EVENT.size * 16:
                return out

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class Chip:
    """``/dev/gpiochipN``. ``ioctl`` and ``opener`` are for the tests."""

    def __init__(self, path: str, ioctl=None, opener=os.open):
        if ioctl is None:
            import fcntl
            ioctl = fcntl.ioctl
        self._ioctl = ioctl
        self.fd = opener(path, os.O_RDWR | os.O_CLOEXEC)

    def info(self) -> dict:
        buf = bytearray(CHIPINFO.size)
        self._ioctl(self.fd, GET_CHIPINFO, buf)
        name, label, lines = CHIPINFO.unpack(buf)
        return {"name": name.split(b"\0")[0].decode(errors="replace"),
                "label": label.split(b"\0")[0].decode(errors="replace"), "lines": lines}

    def request(self, offset: int, pull: str = "up", edges: str = "both", debounce_us: int = DEBOUNCE_US) -> Line:
        """An input line, with its pull and edges. If the kernel won't debounce it, it is asked again without (the
        helper then debounces it itself)."""
        flags = input_flags(pull, edges)
        try:
            buf = pack_request(offset, flags, debounce_us)
            self._ioctl(self.fd, GET_LINE, buf)
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP) or not debounce_us:
                raise
            buf = pack_request(offset, flags, 0)
            self._ioctl(self.fd, GET_LINE, buf)
        (fd,) = struct.unpack_from("=i", buf, REQUEST_FD_AT)
        os.set_blocking(fd, False)
        return Line(fd, offset, self._ioctl)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
