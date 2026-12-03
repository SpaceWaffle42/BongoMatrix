"""The hardware helper: the one process that touches GPIO and I2C (design: hardware-scoping.md, sections 3 and 4).

The display starts it (``broker.Supervisor``) only while Settings > Device > Hardware is on and after the panel is
up, shut in by ``jail.enter`` as kind "helper": its own user (60999), only the device files' groups, its own /dev with
only ``gpiochipN``/``i2c-N`` plus null and urandom, no network, and no /dev/shm (so threads and a plain child process,
never ``multiprocessing``). It runs at nice 10, pinned to cores 0-2 where there are four.

It knows nothing of modules but the owner's id carried by each grant: the broker tells it what is given
(``configure``) and it checks all of that again (``grants.check``, then "UU" addresses) before it requests a pin or
talks to an address. Every I2C message is built here (``i2c.build`` in its worker), to the granted address only.
GPIO edges are debounced (at least 5 ms) and pushed to the broker as they come; a pin firing over 200 times a second
is muted for 10 s ("too noisy").
"""
from __future__ import annotations

import logging
import os
import select
import sys
import threading
import time

from bongo.hardware import grants as grant_rules, rules, wire
from bongo.hardware.worker import SCAN_TIME, Busy, Failed, Worker

log = logging.getLogger("bongo.hardware")

DEBOUNCE = 0.005          # s between two edges of one pin, at least
NOISY_RATE = 200          # edges in a second that mute a pin...
NOISY_FOR = 10.0          # ...for this long
MOST_AT_ONCE = 8          # requests handled at once (more: "busy")
PI_CHIP = "pinctrl-bcm2"  # the label of the Pi's own header GPIO chip (bcm2835, bcm2711...)
CORES = {0, 1, 2}         # where it runs, when the Pi has four cores (the panel's thread is left core 3)


class Helper:
    def __init__(self, spec: dict, out_fd: int, chip=None, worker=None):
        self.spec = spec
        self.out_fd = out_fd
        self.out_lock = threading.Lock()
        self.fake = spec.get("fake") if isinstance(spec.get("fake"), dict) else None
        self.active: list = []                 # the grants that stand, after the last configure
        self.lines: dict = {}                  # pin -> gpio.Line
        self.lines_lock = threading.Lock()
        self.last_edge: dict = {}              # pin -> monotonic s of the last edge passed on
        self.window: dict = {}                 # pin -> [start of the second, edges in it]
        self.muted: dict = {}                  # pin -> monotonic s it is muted until
        self.errored: set = set()              # addresses that failed since the bus last answered well
        self.bus = "ok"
        self.slots = threading.BoundedSemaphore(MOST_AT_ONCE)
        self.wake_r, self.wake_w = os.pipe()
        self.chip, self.gpio_reason = chip, ""
        if self.chip is None:
            self.chip, self.gpio_reason = self._open_chip()
        devices = spec.get("devices") or {}
        if worker is not None:
            self.worker = worker
        elif self.fake is not None:
            self.worker = Worker({"fake": self.fake}, spec.get("root") or _root(), self._worker_changed)
        elif "i2c-1" in devices:
            self.worker = Worker({"bus": "/dev/i2c-1"}, spec.get("root") or _root(), self._worker_changed)
        else:
            self.worker = None

    # -- devices ------------------------------------------------------------------------------------------------------
    def _open_chip(self):
        if self.fake is not None:
            from bongo.hardware.fake import FakeChip
            return FakeChip(self.fake), ""
        if "gpiochip0" not in (self.spec.get("devices") or {}):
            return None, "no GPIO chip"
        from bongo.hardware.gpio import Chip
        try:
            chip = Chip("/dev/gpiochip0")
        except OSError as error:
            return None, f"the GPIO chip couldn't be opened ({wire.REASONS[wire.reason_for_errno(error.errno)]})"
        try:
            label = chip.info()["label"]
        except OSError:
            label = ""
        if not label.startswith(PI_CHIP):              # not the Pi's header pins: no GPIO at all (fail closed)
            chip.close()
            return None, "gpiochip0 isn't the Raspberry Pi's header GPIO"
        return chip, ""

    def ready(self) -> dict:
        reasons = []
        if self.chip is None:
            reasons.append(self.gpio_reason or "no GPIO chip")
        if self.worker is None:
            reasons.append("I2C is off")
        return {"op": "ready", "i2c": self.worker is not None, "gpio": self.chip is not None, "reason": "; ".join(reasons)[:300]}

    # -- talking to the broker ----------------------------------------------------------------------------------------
    def send(self, msg: dict) -> None:
        with self.out_lock:
            try:
                wire.write_all(self.out_fd, wire.encode(msg, wire.MOST_HELPER))
            except (OSError, TimeoutError):
                os._exit(4)                    # the display has gone or stopped reading: nothing left to do

    def serve(self, in_fd: int) -> None:
        reader = wire.Reader(in_fd, wire.MOST_HELPER)
        self.send(self.ready())
        threading.Thread(target=self._watch_lines, daemon=True, name="gpio-edges").start()
        while True:
            try:
                msg = wire.check(reader.read(), wire.BROKER_OPS)
            except wire.WireError as error:
                log.warning("hardware helper: %s; it stops", error)
                return
            except (OSError, TimeoutError):
                return
            if not self.slots.acquire(blocking=False):
                self.send(wire.failure(msg["id"], "busy"))
                continue
            threading.Thread(target=self._answer, args=(msg,), daemon=True).start()

    def _answer(self, msg: dict) -> None:
        try:
            try:
                out = getattr(self, "op_" + msg["op"])(msg)
            except Exception:  # noqa: BLE001 - whatever goes wrong, the broker gets a fixed reason
                log.exception("hardware helper: %s failed", msg["op"])
                out = wire.failure(msg["id"], "unavailable")
            self.send(out)
        finally:
            self.slots.release()

    # -- the ops ------------------------------------------------------------------------------------------------------
    def op_configure(self, msg: dict) -> dict:
        good, bad = grant_rules.check(msg["grants"], msg["panel"], msg["spi"])
        if self.worker is None:
            for g in [g for g in good if g["kind"] == "i2c"]:
                good.remove(g)
                bad.append({"owner": g["owner"], "name": g["name"], "reason": "I2C is off on this Matrix"})
        wanted = [g["address"] for g in good if g["kind"] == "i2c"]
        if wanted:
            try:
                owned = set(self.worker.call({"op": "owned", "addresses": wanted}, 2.0).get("owned", []))
            except (Busy, Failed):
                owned = None
            for g in [g for g in good if g["kind"] == "i2c"]:
                if owned is None or g["address"] in owned:
                    good.remove(g)
                    bad.append({"owner": g["owner"], "name": g["name"], "reason": (
                        f"0x{g['address']:02X} is used by a driver on this Matrix (UU)" if owned is not None
                        else "the bus couldn't be checked")})
        pins = {g["pin"]: g for g in good if g["kind"] != "i2c"}
        with self.lines_lock:
            for pin in [p for p in self.lines if p not in pins or (self.lines[p].pull, self.lines[p].edges)
                        != (pins[p]["pull"], pins[p]["edges"])]:
                self.lines.pop(pin).close()
            for pin, g in pins.items():
                if pin in self.lines:
                    continue
                if self.chip is None:
                    good.remove(g)
                    bad.append({"owner": g["owner"], "name": g["name"], "reason": self.gpio_reason or "no GPIO chip"})
                    continue
                try:
                    line = self.chip.request(pin, g["pull"], g["edges"])
                    line.pull, line.edges = g["pull"], g["edges"]
                    self.lines[pin] = line
                except (OSError, ValueError) as error:
                    good.remove(g)
                    why = wire.REASONS[wire.reason_for_errno(getattr(error, "errno", None))]
                    bad.append({"owner": g["owner"], "name": g["name"], "reason": f"GPIO{pin}: {why}"})
        self.active = good
        os.write(self.wake_w, b"x")
        return {"id": msg["id"], "ok": True, "active": [{"owner": g["owner"], "name": g["name"]} for g in good],
                "refused": bad}

    def _granted(self, owner: str, **match) -> bool:
        return any(g["owner"] == owner and all(g.get(k) == v for k, v in match.items()) for g in self.active)

    def op_i2c(self, msg: dict) -> dict:
        address = msg["address"]
        if not self._granted(msg["owner"], kind="i2c", address=address) or rules.i2c_refusal(address):
            return wire.failure(msg["id"], "refused")
        if self.worker is None:
            return wire.failure(msg["id"], "unavailable")
        try:
            reply = self.worker.call({"op": "i2c", "address": address, "write": msg["write"], "read": msg["read"]},
                                     msg["timeout"])
        except Busy:
            return wire.failure(msg["id"], "busy")
        except Failed as failed:
            self._health(address, False)
            return {**wire.failure(msg["id"], failed.reason), "took": msg["timeout"]}
        self._health(address, reply["ok"] or reply.get("reason") == "no answer")
        out = {k: v for k, v in reply.items() if k in ("ok", "reason", "data", "took")}
        return {"id": msg["id"], **out}

    def op_gpio_value(self, msg: dict) -> dict:
        if not self._granted(msg["owner"], pin=msg["pin"]) or msg["pin"] not in self.lines:
            return wire.failure(msg["id"], "refused")
        try:
            return {"id": msg["id"], "ok": True, "value": self.lines[msg["pin"]].value()}
        except OSError as error:
            return wire.failure(msg["id"], wire.reason_for_errno(error.errno))

    def op_readings(self, msg: dict) -> dict:
        return {"id": msg["id"], "ok": True, "readings": {}}    # (the drivers come in step 8)

    def op_scan(self, msg: dict) -> dict:
        if self.worker is None:
            return wire.failure(msg["id"], "unavailable")
        try:
            reply = self.worker.call({"op": "scan", "addresses": rules.scan_addresses()}, SCAN_TIME)
        except Busy:
            return wire.failure(msg["id"], "busy")
        except Failed as failed:
            self._set_bus("stuck")
            return wire.failure(msg["id"], failed.reason)
        found = reply.get("found", [])
        errors = [f for f in found if f["state"] == "error"]
        # every address errored (no answer at all is not an error): the bus is stuck; anything else: it works
        self._set_bus("stuck" if found and len(errors) == len(rules.scan_addresses()) else "ok")
        if self.bus == "ok":
            self.errored.clear()
        return {"id": msg["id"], "ok": True, "found": found, "took": reply.get("took", 0.0)}

    def op_probe(self, msg: dict) -> dict:
        """The selftest's read timings: a read-byte probe of a found address, ``times`` times."""
        if self.worker is None:
            return wire.failure(msg["id"], "unavailable")
        if msg["address"] not in rules.scan_addresses():
            return wire.failure(msg["id"], "refused")
        times = []
        for _ in range(msg["times"]):
            start = time.monotonic()
            try:
                reply = self.worker.call({"op": "i2c", "address": msg["address"], "write": "", "read": 1}, 0.5)
            except (Busy, Failed) as error:
                return wire.failure(msg["id"], getattr(error, "reason", "busy"))
            if not reply["ok"]:
                return wire.failure(msg["id"], reply["reason"])
            times.append(time.monotonic() - start)
        return {"id": msg["id"], "ok": True, "times": times}

    def op_stats(self, msg: dict) -> dict:
        usage = os.times()
        stats = {"cpu_user": usage.user + usage.children_user, "cpu_system": usage.system + usage.children_system,
                 "rss": float(_rss("self")), "lines": float(len(self.lines)), "grants": float(len(self.active))}
        if self.worker is not None:
            stats.update({"worker_rss": float(_rss(self.worker.proc.pid) if self.worker.proc else 0),
                          "worker_restarts": float(self.worker.restarts), "worker_kills": float(self.worker.kills)})
        return {"id": msg["id"], "ok": True, "stats": stats}

    def op_fake_edge(self, msg: dict) -> dict:
        if self.fake is None or not hasattr(self.chip, "inject"):
            return wire.failure(msg["id"], "refused")
        return {"id": msg["id"], "ok": bool(self.chip.inject(msg["pin"], msg["edge"]))}

    # -- bus health ---------------------------------------------------------------------------------------------------
    def _health(self, address: int, good: bool) -> None:
        if good:
            self.errored.clear()
            self._set_bus("ok")
            return
        self.errored.add(address)
        granted = {g["address"] for g in self.active if g["kind"] == "i2c"}
        if granted and granted <= self.errored:            # every address it talks to has failed since the last good one
            self._set_bus("stuck")

    def _set_bus(self, state: str) -> None:
        if state != self.bus:
            self.bus = state
            self.send({"op": "health", "bus": state})

    def _worker_changed(self) -> None:
        pass

    # -- GPIO edges ---------------------------------------------------------------------------------------------------
    def _watch_lines(self) -> None:
        while True:
            with self.lines_lock:
                lines = dict(self.lines)
            try:
                ready, _, _ = select.select([self.wake_r, *lines.values()], [], [], 1.0)
            except (OSError, ValueError):                 # (a line closed under us by a configure)
                time.sleep(0.05)
                continue
            if self.wake_r in ready:
                os.read(self.wake_r, 64)
            for line in ready:
                if line == self.wake_r:
                    continue
                try:
                    events = line.events()
                except OSError:
                    continue
                for event in events:
                    if event["offset"] in self.lines:      # (the kernel's own word for which line; any other: dropped)
                        self._edge(event["offset"], event)

    def _edge(self, pin: int, event: dict) -> None:
        now = time.monotonic()
        if self.muted.get(pin, 0) > now:
            return
        start, count = self.window.get(pin, (now, 0))
        if now - start >= 1.0:
            start, count = now, 0
        count += 1
        self.window[pin] = (start, count)
        if count > NOISY_RATE:
            self.muted[pin] = now + NOISY_FOR
            self.send({"op": "noisy", "pin": pin, "for": NOISY_FOR})
            return
        at = event["ns"] / 1e9
        if at - self.last_edge.get(pin, -1.0) < DEBOUNCE:
            return
        self.last_edge[pin] = at
        ago = max(0.0, min(3600.0, time.monotonic_ns() / 1e9 - at))
        self.send({"op": "edge", "pin": pin, "edge": event["edge"], "ago": ago})


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _rss(pid) -> int:
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


def main() -> None:
    """The helper's process (started by ``jail.spawn`` with kind "helper"): its spec first, then the broker's requests."""
    from bongo.sandbox import jail, wire as sandbox_wire

    out_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    stdin = sys.stdin.buffer
    try:
        spec, _ = sandbox_wire.recv(stdin)
    except sandbox_wire.WireError:
        return
    try:
        if hasattr(os, "sched_setaffinity") and os.cpu_count() and os.cpu_count() >= 4:
            os.sched_setaffinity(0, CORES)
    except OSError:
        pass
    try:
        jail.enter({**spec, "kind": "helper"})
    except Exception as error:  # noqa: BLE001
        print(f"hardware helper: couldn't shut itself in: {type(error).__name__}", file=sys.stderr)
        sys.exit(2)
    fake = spec.get("fake") if isinstance(spec.get("fake"), dict) else None
    if fake is not None and fake.get("crash") is True:   # the crash-loop fake: it ends as soon as it starts
        os._exit(3)
    Helper(spec, out_fd).serve(stdin.fileno())
