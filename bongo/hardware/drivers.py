"""The drivers for the known kinds of reading (hardware-scoping.md, section 5): SHT3x, SHT4x, AHT20, BME280 and BH1750.
Each is **unverified on hardware**: written from its datasheet and checked only against the fake bus (``fake.sensor``).

They run only in the hardware helper. A driver never touches the bus itself: it is given ``xfer(write, read)``, one
plain I2C transaction through the helper's I2C worker to the sensor's own address (``DriverError`` if it fails), and
``sleep(seconds)`` for a conversion's time. So a driver can't reach another address, and a wedged bus is the worker's
watchdog's business, as for every other transaction. Chips that can stretch the clock are used with their no-stretch
commands: clock stretching is unreliable on the Pi (section 2).

``read()`` gives {kind: value} in the units of ``rules.UNITS``, or raises ``DriverError``.
"""
from __future__ import annotations

import math
import struct


class DriverError(Exception):
    """A read that failed. ``reason``: one of ``wire.REASONS`` ("no answer", "timed out", "bad data"...)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def crc8(data: bytes) -> int:
    """Sensirion's CRC-8, also the AHT20's: polynomial 0x31 (x^8 + x^5 + x^4 + 1), initial value 0xFF, no reflection,
    no final XOR (SHT3x datasheet section 4.12, SHT4x datasheet section 4.4, AHT20 datasheet section 5.4)."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _words(data: bytes, count: int) -> list:
    """``count`` 16-bit words, each followed by its CRC (Sensirion's layout). DriverError("bad data") on a mismatch."""
    if len(data) < 3 * count:
        raise DriverError("bad data")
    out = []
    for k in range(count):
        word = data[3 * k:3 * k + 2]
        if crc8(word) != data[3 * k + 2]:
            raise DriverError("bad data")
        out.append(int.from_bytes(word, "big"))
    return out


class Driver:
    kinds: tuple = ()

    def __init__(self, xfer, sleep):
        self.xfer, self.sleep = xfer, sleep

    def read(self) -> dict:
        raise NotImplementedError


class SHT3x(Driver):
    """Sensirion SHT3x-DIS (datasheet v6, 2019). Single shot, high repeatability, clock stretching disabled: command
    0x2400 (Table 9); at most 15.5 ms (Table 4); then 6 bytes: T, CRC, RH, CRC. T = -45 + 175 S/65535,
    RH = 100 S/65535 (section 4.13)."""
    kinds = ("temperature", "humidity")
    MEASURE, WAIT = b"\x24\x00", 0.02

    def read(self) -> dict:
        self.xfer(self.MEASURE, 0)
        self.sleep(self.WAIT)
        t, rh = _words(self.xfer(b"", 6), 2)
        return {"temperature": -45 + 175 * t / 65535, "humidity": max(0.0, min(100.0, 100 * rh / 65535))}


class SHT4x(Driver):
    """Sensirion SHT4x (datasheet v6.6). Measure T and RH with high precision: command 0xFD, at most 8.3 ms (section
    4.5); then 6 bytes: T, CRC, RH, CRC. T = -45 + 175 S/65535, RH = -6 + 125 S/65535, cropped to 0-100 (section 4.6)."""
    kinds = ("temperature", "humidity")
    MEASURE, WAIT = b"\xfd", 0.01

    def read(self) -> dict:
        self.xfer(self.MEASURE, 0)
        self.sleep(self.WAIT)
        t, rh = _words(self.xfer(b"", 6), 2)
        return {"temperature": -45 + 175 * t / 65535, "humidity": max(0.0, min(100.0, -6 + 125 * rh / 65535))}


class AHT20(Driver):
    """Aosong AHT20 (datasheet v1.1, section 5.4). Status: command 0x71, one byte (bit 3: calibrated, bit 7: busy);
    not calibrated: initialise with 0xBE 0x08 0x00. Measure: 0xAC 0x33 0x00, wait 80 ms, then 7 bytes: status, 20 bits
    of RH, 20 bits of T, CRC-8 (0x31, initial 0xFF) over the first six. RH = S/2^20 * 100, T = S/2^20 * 200 - 50."""
    kinds = ("temperature", "humidity")
    STATUS, INIT, MEASURE, WAIT = b"\x71", b"\xbe\x08\x00", b"\xac\x33\x00", 0.08

    def __init__(self, xfer, sleep):
        super().__init__(xfer, sleep)
        self.ready = False

    def read(self) -> dict:
        if not self.ready:
            self.xfer(self.STATUS, 0)
            status = self.xfer(b"", 1)
            if not status[0] & 0x08:
                self.xfer(self.INIT, 0)
                self.sleep(0.01)
            self.ready = True
        self.xfer(self.MEASURE, 0)
        self.sleep(self.WAIT)
        data = self.xfer(b"", 7)
        if len(data) < 7 or crc8(data[:6]) != data[6]:
            raise DriverError("bad data")
        if data[0] & 0x80:                                  # still measuring: asked again at the next read
            raise DriverError("timed out")
        rh = (data[1] << 12) | (data[2] << 4) | (data[3] >> 4)
        t = ((data[3] & 0x0F) << 16) | (data[4] << 8) | data[5]
        return {"temperature": t / 2 ** 20 * 200 - 50, "humidity": max(0.0, min(100.0, rh / 2 ** 20 * 100))}


class BME280(Driver):
    """Bosch BME280 (datasheet BST-BME280-DS002, rev 1.6). No CRC: the chip id (register 0xD0 = 0x60, section 5.4.1) is
    checked once, with the trimming values (0x88-0xA1 and 0xE1-0xE7, section 4.2.2). Each read is one forced
    measurement, oversampling x1: ctrl_hum 0xF2 = 0x01, then ctrl_meas 0xF4 = 0x25 (section 5.4); about 10 ms (section
    9.1); then 8 bytes from 0xF7: pressure, temperature, humidity. Compensated with the datasheet's double-precision
    formulas (section 8.1)."""
    kinds = ("temperature", "humidity", "pressure")
    CHIP_ID, WAIT = 0x60, 0.015

    def __init__(self, xfer, sleep):
        super().__init__(xfer, sleep)
        self.trim = None

    def _register(self, reg: int, count: int) -> bytes:
        data = self.xfer(bytes([reg]), count)
        if len(data) != count:
            raise DriverError("bad data")
        return data

    def _trimming(self) -> dict:
        if self._register(0xD0, 1)[0] != self.CHIP_ID:
            raise DriverError("bad data")                     # (a BMP280 is 0x58: no humidity, not this driver)
        a = self._register(0x88, 26)
        b = self._register(0xE1, 7)
        t1, t2, t3, p1, p2, p3, p4, p5, p6, p7, p8, p9 = struct.unpack("<HhhHhhhhhhhh", a[:24])
        h4 = (b[3] << 4) | (b[4] & 0x0F)
        h5 = (b[5] << 4) | (b[4] >> 4)
        return {"T": (t1, t2, t3), "P": (p1, p2, p3, p4, p5, p6, p7, p8, p9),
                "H": (a[25], struct.unpack("<h", b[0:2])[0], b[2], h4 - 4096 if h4 & 0x800 else h4,
                      h5 - 4096 if h5 & 0x800 else h5, struct.unpack("b", b[6:7])[0])}

    def read(self) -> dict:
        if self.trim is None:
            self.trim = self._trimming()
        self.xfer(b"\xf2\x01", 0)
        self.xfer(b"\xf4\x25", 0)
        self.sleep(self.WAIT)
        d = self._register(0xF7, 8)
        adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
        adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
        adc_h = (d[6] << 8) | d[7]
        if adc_t == 0x80000:                                  # (the "skipped" value: no measurement was made)
            raise DriverError("bad data")
        t, t_fine = compensate_t(adc_t, self.trim["T"])
        out = {"temperature": t}
        if adc_p != 0x80000:
            p = compensate_p(adc_p, t_fine, self.trim["P"])
            if p:
                out["pressure"] = p / 100.0
        if adc_h != 0x8000:
            out["humidity"] = compensate_h(adc_h, t_fine, self.trim["H"])
        return out


def compensate_t(adc_t: int, trim) -> tuple:
    """(°C, t_fine): BME280 datasheet section 8.1, bme280_compensate_T_double."""
    t1, t2, t3 = trim
    var1 = (adc_t / 16384.0 - t1 / 1024.0) * t2
    var2 = (adc_t / 131072.0 - t1 / 8192.0) ** 2 * t3
    t_fine = var1 + var2
    return t_fine / 5120.0, t_fine


def compensate_p(adc_p: int, t_fine: float, trim) -> float:
    """Pa: BME280 datasheet section 8.1, bme280_compensate_P_double (0 if it can't be worked out)."""
    p1, p2, p3, p4, p5, p6, p7, p8, p9 = trim
    var1 = t_fine / 2.0 - 64000.0
    var2 = var1 * var1 * p6 / 32768.0
    var2 = var2 + var1 * p5 * 2.0
    var2 = var2 / 4.0 + p4 * 65536.0
    var1 = (p3 * var1 * var1 / 524288.0 + p2 * var1) / 524288.0
    var1 = (1.0 + var1 / 32768.0) * p1
    if var1 == 0:
        return 0.0
    p = 1048576.0 - adc_p
    p = (p - var2 / 4096.0) * 6250.0 / var1
    var1 = p9 * p * p / 2147483648.0
    var2 = p * p8 / 32768.0
    return p + (var1 + var2 + p7) / 16.0


def compensate_h(adc_h: int, t_fine: float, trim) -> float:
    """%RH: BME280 datasheet section 8.1, bme280_compensate_H_double, cropped to 0-100."""
    h1, h2, h3, h4, h5, h6 = trim
    h = t_fine - 76800.0
    h = (adc_h - (h4 * 64.0 + h5 / 16384.0 * h)) * (h2 / 65536.0 * (1.0 + h6 / 67108864.0 * h * (1.0 + h3 / 67108864.0 * h)))
    h = h * (1.0 - h1 * h / 524288.0)
    return max(0.0, min(100.0, h))


class BH1750(Driver):
    """ROHM BH1750FVI (datasheet 2011.11, rev D). Power on: 0x01; one-time high-resolution mode: 0x20, at most 180 ms;
    then 2 bytes. lx = count / 1.2 (measurement accuracy 1.2 typical). No CRC."""
    kinds = ("light",)
    POWER_ON, MEASURE, WAIT = b"\x01", b"\x20", 0.18

    def read(self) -> dict:
        self.xfer(self.POWER_ON, 0)
        self.xfer(self.MEASURE, 0)
        self.sleep(self.WAIT)
        data = self.xfer(b"", 2)
        if len(data) != 2:
            raise DriverError("bad data")
        return {"light": int.from_bytes(data, "big") / 1.2}


# What a reading can be (each chip's datasheet range, a little wide): outside it, or not a finite number, the answer is
# taken as bad data, never passed on (the BME280 has no CRC: a corrupt trimming value can give ~2e10 hPa).
PLAUSIBLE = {"temperature": (-40.0, 125.0), "humidity": (0.0, 100.0), "pressure": (300.0, 1100.0), "light": (0.0, 70000.0)}


def plausible(values: dict) -> bool:
    """Every value a finite number of a known kind, within ``PLAUSIBLE``."""
    return all(kind in PLAUSIBLE and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               and PLAUSIBLE[kind][0] <= v <= PLAUSIBLE[kind][1] for kind, v in values.items())


CLASSES = {"sht3x": SHT3x, "sht4x": SHT4x, "aht20": AHT20, "bme280": BME280, "bh1750": BH1750}   # (rules.DRIVERS: the same)


def make(name: str, xfer, sleep) -> Driver:
    return CLASSES[name](xfer, sleep)
