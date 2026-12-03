"""The rules for pins and addresses on a Matrix that has extra hardware beside its panel (design: hardware-scoping.md,
sections 2, 6 and 7). Pure: it opens no device, reads no file (bar ``read_overlay_facts`` and ``i2c_bus_present``, which
only look) and
imports nothing from the rest of Bongo, so it can be tested anywhere. Nothing here is imported at start-up unless the
Hardware switch is on.

Everything fails closed. A panel wiring this file doesn't know gives no GPIO at all (I2C still works). The panel's own
pins, GPIO4 and GPIO18 (output enable, jumpered together on the Adafruit HAT), the HAT's clock at I2C 0x68 and the
kernel's reserved I2C addresses are never offered.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable, Optional

# --- the panel's wiring: hzeller/rpi-rgb-led-matrix, lib/hardware-mapping.c (GPIO numbers, not header pins) ---------------
# Only parallel chain 0 (p0_*) is wired on either mapping: neither defines p1_* or p2_*.
_COMMON = {"clock": 17, "strobe": 21, "a": 22, "b": 26, "c": 27, "d": 20, "e": 24,
           "p0_r1": 5, "p0_g1": 13, "p0_b1": 6, "p0_r2": 12, "p0_g2": 16, "p0_b2": 23}
MAPPINGS: dict[str, dict[str, int]] = {
    "adafruit-hat": {"output_enable": 4, **_COMMON},
    "adafruit-hat-pwm": {"output_enable": 18, **_COMMON},   # the PWM modification: the only change
}
ENABLE_PINS = frozenset({4, 18})   # reserved on both: the HAT's jumper ties them together, and 18 is the PWM pin
ROW_E_FROM_ROWS = 64               # a panel this tall or taller also drives row address E (GPIO24)
ALL_GPIO = frozenset(range(28))    # the Pi's header GPIO0-GPIO27

# Never offered, whatever the panel: HAT ID EEPROM (0, 1), I2C bus 1 (2, 3), UART (14, 15: later, not in v1)
SYSTEM_PINS = frozenset({0, 1, 2, 3, 14, 15})
FREE_PINS = (19, 25)               # unused on the HAT
SPI_PINS = (7, 8, 9, 10, 11)       # SPI0: offered as plain inputs only while the SPI overlay is checked to be off
# The header pin of each GPIO that can ever be offered, for the owner wiring it (Settings > Device > Hardware, a module's card)
HEADER_PINS = {7: 26, 8: 24, 9: 21, 10: 19, 11: 23, 19: 35, 25: 22}
# (GPIO24 is never offered, even with a short panel: it is only ever in the deny-list, for 64 rows or more)


@dataclass(frozen=True)
class Deny:
    """What the panel keeps: ``pins`` are never given to a module. ``known`` is False when the wiring is refused or not
    recognised: then ``pins`` is every GPIO (none is offered) and ``reason`` says why."""
    known: bool
    pins: frozenset
    reason: str = ""


def _whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def deny_list(mapping, rows, parallel=1) -> Deny:
    """The panel's pins for this hardware mapping, rows and parallel, plus GPIO4 and GPIO18 always. Anything unknown,
    unset or odd fails closed (every GPIO denied)."""
    if not isinstance(mapping, str) or mapping not in MAPPINGS:
        return Deny(False, ALL_GPIO, "GPIO isn't available with this panel's wiring (hardware mapping: "
                                     f"{mapping if isinstance(mapping, str) and mapping else 'not set'})")
    if not _whole(rows) or rows < 1:
        return Deny(False, ALL_GPIO, "GPIO isn't available: the panel's number of rows isn't known")
    if not _whole(parallel) or parallel != 1:
        # Neither Adafruit mapping wires a second or third chain (no p1_*, p2_*): refuse rather than guess
        return Deny(False, ALL_GPIO, "GPIO isn't available: this panel wiring supports one parallel chain only")
    wiring = MAPPINGS[mapping]
    pins = {pin for name, pin in wiring.items() if name != "e"} | ENABLE_PINS
    if rows >= ROW_E_FROM_ROWS:
        pins.add(wiring["e"])
    return Deny(True, frozenset(pins))


# --- SPI and UART: read from the system, never trusted --------------------------------------------------------------------
@dataclass(frozen=True)
class OverlayFacts:
    """What the system says. ``True`` on, ``False`` off, ``None`` could not be told (treated as on: fail closed)."""
    spi: Optional[bool] = None
    uart: Optional[bool] = None


def spi_state(facts: Optional[OverlayFacts]) -> str:
    """"off" only when the system said so; "on" or "unknown" keep GPIO7-11 away from modules."""
    spi = getattr(facts, "spi", None)
    return "off" if spi is False else "on" if spi is True else "unknown"


def uart_state(facts: Optional[OverlayFacts]) -> str:
    """The same for the UART (GPIO14/15 are not offered in v1 either way: this is for the selftest report)."""
    uart = getattr(facts, "uart", None)
    return "off" if uart is False else "on" if uart is True else "unknown"


def _listing(path: str) -> Optional[list]:
    try:
        return os.listdir(path)
    except OSError:
        return None


def read_overlay_facts(root: str = "/") -> OverlayFacts:
    """Look at the system (``root`` is where tests put a fake tree). Never raises. It reads the kernel's view, not
    config.txt: SPI is on if a spidev node, an SPI controller or an SPI device is there; it is off only if /sys is
    readable and none is. (Unverified on hardware.)

    The UART result is report-only (the selftest) and must never gate a pin: GPIO14/15 are never offered anyway, and
    a ttyAMA0-only heuristic would be wrong on Pis whose console UART is the PL011."""
    def at(*parts):
        return os.path.join(root, *parts)
    sysfs = _listing(at("sys", "class"))
    readable = bool(sysfs)
    dev = _listing(at("dev")) or []
    spi_on = (any(n.startswith("spidev") for n in dev) or bool(_listing(at("sys", "class", "spi_master")))
              or bool(_listing(at("sys", "bus", "spi", "devices"))))
    uart_on = any(n in ("serial0", "ttyS0") for n in dev) or os.path.exists(at("sys", "class", "tty", "ttyS0"))
    return OverlayFacts(spi=True if spi_on else (False if readable else None),
                        uart=True if uart_on else (False if readable else None))


# --- the GPIO inputs that remain --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class GpioRules:
    available: bool      # False: no GPIO at all (the box says ``reason``)
    reason: str
    denied: frozenset    # the panel's pins (with 4 and 18)
    free: tuple          # GPIO numbers a module may be given as inputs, sorted
    spi: str             # "off", "on" or "unknown"


def gpio_rules(mapping, rows, parallel=1, facts: Optional[OverlayFacts] = None) -> GpioRules:
    """What is left for modules: GPIO19 and GPIO25, and GPIO7-11 as plain inputs only while the SPI overlay is
    checked to be off. Enforcement must use this allow-list (``free``, or ``gpio_refusal``), never ``denied`` alone:
    GPIO24 is left out of ``denied`` below 64 rows but is never offered."""
    deny = deny_list(mapping, rows, parallel)
    spi = spi_state(facts)
    if not deny.known:
        return GpioRules(False, deny.reason, deny.pins, (), spi)
    offered = set(FREE_PINS) | (set(SPI_PINS) if spi == "off" else set())
    return GpioRules(True, "", deny.pins, tuple(sorted(offered - deny.pins - SYSTEM_PINS)), spi)


def gpio_refusal(pin, rules: GpioRules) -> Optional[str]:
    """Why a pin may not be given to a module, or None if it may."""
    if not _whole(pin) or pin not in ALL_GPIO:
        return "not a GPIO pin on this Matrix"
    if not rules.available:
        return rules.reason
    if pin in rules.denied:
        return f"GPIO{pin} is used by the panel"
    if pin in SYSTEM_PINS:
        return f"GPIO{pin} is used by the system (HAT ID, I2C or UART)"
    if pin in SPI_PINS and rules.spi != "off":
        return f"GPIO{pin} is an SPI pin and SPI isn't checked to be off"
    if pin not in rules.free:
        return f"GPIO{pin} isn't offered"
    return None


# --- I2C addresses ------------------------------------------------------------------------------------------------------------
HAT_CLOCK = 0x68
I2C_REFUSED = tuple(range(0x00, 0x08)) + tuple(range(0x78, 0x80)) + (HAT_CLOCK,)
EEPROM_RANGE = range(0x50, 0x58)
POWER_RANGES = (range(0x36, 0x37), range(0x6A, 0x6C))   # battery gauge; chargers (not 0x40-0x4F: that holds common sensors)
EEPROM_WARNING = "It can overwrite the data stored on this chip."
POWER_WARNING = ("This is often a power or charging chip: changing its settings can affect what it powers.")
SCAN_SKIP = tuple(range(0x30, 0x38)) + tuple(range(0x50, 0x60)) + (HAT_CLOCK,)   # the scan never probes these


def parse_address(value) -> int:
    """A 7-bit address from an int or a "0x62" string. ValueError for anything else."""
    if isinstance(value, str):
        try:
            value = int(value.strip(), 16) if value.strip().lower().startswith("0x") else None
        except ValueError:
            value = None
    if not _whole(value) or not 0 <= value <= 0x7F:
        raise ValueError("an I2C address is a 7-bit number, such as 0x62")
    return value


def i2c_refusal(address) -> Optional[str]:
    """Why an address can never be given to a module, or None."""
    try:
        address = parse_address(address)
    except ValueError as error:
        return str(error)
    if address == HAT_CLOCK:
        return "0x68 is the HAT's clock"
    if address < 0x08 or address > 0x77:
        return f"0x{address:02X} is reserved by the I2C standard"
    return None


def i2c_warning(address) -> Optional[str]:
    """The review's warning for an allowed address with a risk, or None (a refused address has no warning: it is refused)."""
    if i2c_refusal(address) is not None:
        return None
    address = parse_address(address)
    if address in EEPROM_RANGE:
        return EEPROM_WARNING
    if any(address in r for r in POWER_RANGES):
        return POWER_WARNING
    return None


def i2c_default_ok(address) -> bool:
    """Only an address with no refusal and no warning is ever offered as a default in the address picker."""
    return i2c_refusal(address) is None and i2c_warning(address) is None


def i2c_bus_present(root: str = "/") -> bool:
    """Is I2C bus 1 switched on (its device node there)? Only looks: never opens it. Asked only while Hardware is on."""
    return os.path.exists(os.path.join(root, "dev", "i2c-1"))


def scan_addresses() -> list:
    """The addresses 'Look for I2C devices' probes."""
    return [a for a in range(0x08, 0x78) if a not in SCAN_SKIP]


# --- the known kinds: the sensors the core has drivers for (hardware-scoping.md, section 5) ----------------------------------
# Each is marked "unverified" in the box until real reports come in. The drivers themselves (bongo/hardware/drivers.py)
# run only in the hardware helper; this table is pure, for the box and the cards.
DRIVERS = {
    "sht3x": {"label": "SHT3x", "addresses": (0x44, 0x45), "kinds": ("temperature", "humidity")},
    "sht4x": {"label": "SHT4x", "addresses": (0x44, 0x45, 0x46), "kinds": ("temperature", "humidity")},
    "aht20": {"label": "AHT20", "addresses": (0x38,), "kinds": ("temperature", "humidity")},
    "bme280": {"label": "BME280", "addresses": (0x76, 0x77), "kinds": ("temperature", "humidity", "pressure")},
    "bh1750": {"label": "BH1750", "addresses": (0x23,), "kinds": ("light",)},   # (not 0x5C: the scan never looks there)
}
UNITS = {"temperature": "°C", "humidity": "%", "pressure": "hPa", "light": "lx"}


def drivers_at(address) -> list:
    """The drivers whose chip can be at ``address`` (none: it can't be set up as a sensor)."""
    try:
        address = parse_address(address)
    except ValueError:
        return []
    return [name for name, d in DRIVERS.items() if address in d["addresses"]]


# --- a panel change that would clash with what is assigned --------------------------------------------------------------------
@dataclass(frozen=True)
class Clash:
    module: str
    name: str
    pin: int
    reason: str


GPIO_KINDS = ("gpio_in", "button")


def panel_clashes(assignments: Iterable[dict], mapping, rows, parallel=1, facts: Optional[OverlayFacts] = None) -> list:
    """Which GPIO assignments would collide with a proposed panel (mapping, rows, parallel). Each assignment is a dict:
    {"module", "name", "kind": "gpio_in" or "button" (others, such as "i2c", are not pins and never clash), "pin"}.
    ``facts``: the SPI state (left out, SPI pins count as clashing: fail closed). An empty list means the change is safe."""
    rules = gpio_rules(mapping, rows, parallel, facts)
    found = []
    for item in assignments:
        if not isinstance(item, dict) or item.get("kind") not in GPIO_KINDS:
            continue
        reason = gpio_refusal(item.get("pin"), rules)
        if reason:
            found.append(Clash(str(item.get("module", "")), str(item.get("name", "")), item.get("pin"), reason))
    return found
