"""A small pure-Python reader of the kernel's I2C character device (``/dev/i2c-N``): one transaction is built here, by
the helper's I2C worker, as at most two plain 7-bit messages (a write, then a read) through the ``I2C_RDWR`` ``ioctl``
(linux/i2c-dev.h, linux/i2c.h). No 10-bit addressing, no general call, and no flag that skips an acknowledgement or a
start condition: the only flag ever set is ``I2C_M_RD``. No ``smbus2`` (design: hardware-scoping.md, section 4).
Unverified on hardware.

Used only inside the hardware helper's I2C worker, while Settings > Device > Hardware is on.
"""
from __future__ import annotations

import ctypes
import errno
import os

from bongo.hardware import rules

I2C_SLAVE = 0x0703        # (only to ask whether a kernel driver owns an address: EBUSY means "UU")
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001
MOST_WRITE, MOST_READ = 32, 64


class Message(ctypes.Structure):          # struct i2c_msg
    _fields_ = [("addr", ctypes.c_uint16), ("flags", ctypes.c_uint16), ("len", ctypes.c_uint16),
                ("buf", ctypes.POINTER(ctypes.c_uint8))]


class RdWr(ctypes.Structure):             # struct i2c_rdwr_ioctl_data
    _fields_ = [("msgs", ctypes.POINTER(Message)), ("nmsgs", ctypes.c_uint32)]


def allowed(address) -> bool:
    """A plain 7-bit address that may ever be talked to: not the reserved ranges (general call is 0x00), not the HAT's
    clock."""
    return isinstance(address, int) and not isinstance(address, bool) and rules.i2c_refusal(address) is None


def build(address: int, write: bytes, read: int):
    """(RdWr, its messages, the read buffer or None) for one transaction. ValueError for anything not allowed."""
    if not allowed(address):
        raise ValueError("not an address that may be used")
    if not isinstance(write, (bytes, bytearray)) or len(write) > MOST_WRITE:
        raise ValueError("too much to write")
    if not isinstance(read, int) or not 0 <= read <= MOST_READ:
        raise ValueError("too much to read")
    if not write and not read:
        raise ValueError("nothing to do")
    parts, keep = [], []
    if write:
        wbuf = (ctypes.c_uint8 * len(write)).from_buffer_copy(bytes(write))
        keep.append(wbuf)
        parts.append(Message(address, 0, len(write), ctypes.cast(wbuf, ctypes.POINTER(ctypes.c_uint8))))
    rbuf = None
    if read:
        rbuf = (ctypes.c_uint8 * read)()
        keep.append(rbuf)
        parts.append(Message(address, I2C_M_RD, read, ctypes.cast(rbuf, ctypes.POINTER(ctypes.c_uint8))))
    msgs = (Message * len(parts))(*parts)
    keep.append(msgs)
    data = RdWr(ctypes.cast(msgs, ctypes.POINTER(Message)), len(parts))
    for m in msgs:                                    # (said twice: checked again as built)
        if m.addr != address or m.flags not in (0, I2C_M_RD) or m.addr > 0x7F:
            raise ValueError("a message that may not be sent")
    return data, keep, rbuf


class Bus:
    """``/dev/i2c-N``. ``ioctl`` and ``opener`` are for the tests."""

    def __init__(self, path: str, ioctl=None, opener=os.open):
        if ioctl is None:
            import fcntl
            ioctl = fcntl.ioctl
        self._ioctl = ioctl
        self.fd = opener(path, os.O_RDWR | os.O_CLOEXEC)

    def transfer(self, address: int, write: bytes = b"", read: int = 0) -> bytes:
        """Write ``write`` (if any), then read ``read`` bytes (if any), as one transaction. OSError from the kernel."""
        data, keep, rbuf = build(address, write, read)
        self._ioctl(self.fd, I2C_RDWR, bytearray(bytes(data)))   # (a copy of the struct: its pointers are ours)
        return bytes(rbuf) if rbuf is not None else b""

    def probe(self, address: int) -> bool:
        """The scan's read-byte probe: True if something acknowledged. OSError for anything but a plain "no answer"."""
        try:
            self.transfer(address, b"", 1)
            return True
        except OSError as error:
            if error.errno in (errno.ENXIO, errno.EREMOTEIO):
                return False
            raise

    def owned(self, address: int) -> bool:
        """Whether a kernel driver owns ``address`` (``i2cdetect``'s "UU"): asking to talk to it is refused as busy."""
        try:
            self._ioctl(self.fd, I2C_SLAVE, address)
            return False
        except OSError as error:
            if error.errno == errno.EBUSY:
                return True
            raise

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass
