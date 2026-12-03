"""``bongo hardware selftest``: the report the guide asks the first person who wires something up to send, with Logs >
Download logs (design: hardware-scoping.md, section 7). It says the panel's wiring and what that leaves, the SPI and
UART state, whether I2C is on, the devices found, how long reads take while the panel plays, and the helper's CPU and
memory. With the Hardware switch off it only says what the rules give, and starts and scans nothing.

It starts a helper of its own (jailed like the display's, so run it with sudo on a Matrix), never sets up any pin,
and only probes addresses the scan may probe.
"""
from __future__ import annotations

import os
import platform
import statistics
import time

from bongo.hardware import rules

PROBES = 20            # reads per device found, for the timings
MOST_TIMED = 4         # devices timed


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.2f} ms"


def report(config: dict, fake_path: str | None = None, wait: float = 20.0, enforced: bool | None = None) -> str:
    from bongo import __version__, config as cfg
    from bongo.panel import panel_driver

    lines = [f"Bongo Matrix hardware selftest, version {__version__} (experimental, untested on real hardware)",
             f"When: {time.strftime('%Y-%m-%d %H:%M:%S %z')}; {platform.machine()}, Python {platform.python_version()}"]
    on = cfg.hardware_enabled(config)
    panel = config.get("panel") if isinstance(config.get("panel"), dict) else {}
    mapping, rows, parallel = panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel", 1)
    facts = rules.read_overlay_facts()
    deny = rules.deny_list(mapping, rows, parallel)
    gpio = rules.gpio_rules(mapping, rows, parallel, facts)
    lines += [f"Hardware switch: {'on' if on else 'off'}",
              f"Panel: mapping {mapping}, {rows} rows, parallel {parallel}",
              "Kept by the panel (never offered): " + (", ".join(f"GPIO{p}" for p in sorted(deny.pins)) if deny.known
                                                      else f"every pin ({deny.reason})"),
              f"SPI: {rules.spi_state(facts)}; UART: {rules.uart_state(facts)} (report only)",
              "Free for modules: " + (", ".join(f"GPIO{p}" for p in gpio.free) if gpio.available else f"none ({gpio.reason})"),
              f"I2C: {'on (/dev/i2c-1 is there)' if os.path.exists('/dev/i2c-1') else 'off (no /dev/i2c-1)'}, "
              "100 kHz by default; 0x68 is the HAT's clock",
              "Display: " + (f"playing (the display is running, pid {driver})" if (driver := panel_driver())
                           else "not playing (the display isn't running: timings are without it)"),
              f"In Docker: {'yes' if os.path.exists('/.dockerenv') else 'no'}"]
    if not on and not fake_path:
        lines.append("Hardware is off: nothing was started or scanned.")
        return "\n".join(lines)
    from bongo.hardware import broker, fake as fakes   # (only now: off, nothing of the helper is loaded)
    fake = fakes.load(fake_path) if fake_path else None
    if fake_path and fake is None:
        lines.append(f"Fake bus: {fake_path} couldn't be read")
        return "\n".join(lines)
    if fake is not None:
        lines.append(f"Fake bus: {fake_path}")
    supervisor = broker.Supervisor(lambda: config, fake=fake, enforced=enforced, configure=False).start()
    try:
        deadline = time.monotonic() + wait
        while supervisor.state == "starting" and time.monotonic() < deadline:
            time.sleep(0.1)
        if supervisor.state != "running":
            lines.append(f"Helper: unavailable ({supervisor.reason or 'it did not start in time'})")
            return "\n".join(lines)
        ready = supervisor.ready
        lines.append(f"Helper: running (GPIO {'yes' if ready.get('gpio') else 'no'}, I2C {'yes' if ready.get('i2c') else 'no'}"
                     + (f"; {ready['reason']}" if ready.get("reason") else "") + ")")
        if ready.get("i2c"):
            scan = supervisor.ask({"op": "scan"}, 12.0)
            if scan.get("ok"):
                found = scan.get("found", [])
                errors = sum(1 for f in found if f["state"] == "error")
                shown = [f"0x{f['address']:02x}" + (" (UU: a driver has it)" if f["state"] == "uu" else "")
                         for f in found if f["state"] != "error"]
                lines.append(f"Scan: {', '.join(shown) if shown else 'nothing found'}"
                             + (f"; {errors} addresses gave errors" if errors else "")
                             + f" ({_ms(scan.get('took', 0.0))}; 0x30-0x37, 0x50-0x5F and 0x68 not probed)")
                if supervisor.bus == "stuck":
                    lines.append("Bus: seems stuck (every address gave an error): check the wiring")
                for f in [f for f in found if f["state"] == "found"][:MOST_TIMED]:
                    timed = supervisor.ask({"op": "probe", "address": f["address"], "times": PROBES}, 30.0)
                    if timed.get("ok") and timed.get("times"):
                        t = timed["times"]
                        lines.append(f"Reads at 0x{f['address']:02x}: {len(t)} one-byte reads, min {_ms(min(t))}, "
                                     f"median {_ms(statistics.median(t))}, max {_ms(max(t))}")
                    else:
                        lines.append(f"Reads at 0x{f['address']:02x}: {timed.get('reason', 'failed')}")
            else:
                lines.append(f"Scan: {scan.get('reason', 'failed')}")
        stats = supervisor.ask({"op": "stats"}, 5.0)
        if stats.get("ok"):
            s = stats["stats"]
            lines.append(f"Helper CPU: {s.get('cpu_user', 0):.2f} s user, {s.get('cpu_system', 0):.2f} s system; memory "
                         f"{s.get('rss', 0) / 1e6:.1f} MB, I2C worker {s.get('worker_rss', 0) / 1e6:.1f} MB "
                         f"(started {int(s.get('worker_restarts', 0))}x, killed {int(s.get('worker_kills', 0))}x)")
    finally:
        supervisor.stop()
    return "\n".join(lines)
