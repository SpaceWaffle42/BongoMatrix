"""What modules are given, checked again at every configure (design: hardware-scoping.md, sections 2, 4 and 6): by the
broker before it tells the helper, and by the helper again before it touches a pin or an address. Pure: no device.

A grant is {"owner": module id, "name": its own name for the device, "kind": "gpio_in", "button" or "i2c", and "pin",
"pull", "edges" (GPIO) or "address" (I2C, a number)}.
"""
from __future__ import annotations

from bongo.hardware import rules


def check(grants: list, panel: dict, spi: str) -> tuple[list, list]:
    """(the grants that stand, [{"owner", "name", "reason"}] for the ones that don't). A pin must be one the panel's
    wiring leaves free (the allow-list, with GPIO7-11 only when SPI was checked to be off); an address must not be
    refused. A pin or an address that turns up twice is refused both times (it can't be anyone's: fail closed)."""
    panel = panel if isinstance(panel, dict) else {}
    facts = rules.OverlayFacts(spi={"off": False, "on": True}.get(spi))
    gpio = rules.gpio_rules(panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel", 1), facts)
    pins, addresses = {}, {}
    for g in grants:
        if g.get("kind") == "i2c":
            addresses[g.get("address")] = addresses.get(g.get("address"), 0) + 1
        else:
            pins[g.get("pin")] = pins.get(g.get("pin"), 0) + 1
    good, bad = [], []
    for g in grants:
        if g.get("kind") == "i2c":
            why = rules.i2c_refusal(g.get("address"))
            if why is None and addresses[g.get("address")] > 1:
                why = f"0x{g['address']:02X} is given twice"
        elif g.get("kind") in ("gpio_in", "button"):
            why = rules.gpio_refusal(g.get("pin"), gpio)
            if why is None and pins[g.get("pin")] > 1:
                why = f"GPIO{g['pin']} is given twice"
        else:
            why = "not a kind of hardware"
        if why:
            bad.append({"owner": str(g.get("owner", "")), "name": str(g.get("name", "")), "reason": why[:200]})
        else:
            good.append(g)
    return good, bad
