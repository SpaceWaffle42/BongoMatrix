"""The I2C worker: a child process of the hardware helper that does the bus's transactions, one at a time
(design: hardware-scoping.md, section 4). A transaction stuck in the kernel (a wedged bus) can't be interrupted, so
the helper keeps the worker on a watchdog (``Worker``): a request that runs past its time is "timed out", every
request after it fails fast with "the bus is busy" while the worker is stuck, and the worker is killed and started
again after ``KILL_AFTER`` timeouts in a row or once it has been stuck for ``STUCK_KILL`` seconds.

It is a plain child process with pipes (``subprocess``), never ``multiprocessing``: the helper's jail has no /dev/shm.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time

from bongo.hardware import wire

log = logging.getLogger("bongo.hardware")

KILL_AFTER = 3          # timeouts in a row before the worker is killed and started again
STUCK_KILL = 3.0        # s a request may run past its deadline before the worker is killed anyway
START_REST = (0.5, 2, 5, 15, 30)   # s before starting it again after 1, 2, 3... kills or crashes in a row
SCAN_TIME = 8.0         # s for a whole scan


class Busy(Exception):
    """The worker can't take a request now (stuck or restarting): fail fast."""


class Failed(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# -- in the worker ----------------------------------------------------------------------------------------------------
def _serve(bus, read_fd: int, write_fd: int) -> None:
    reader = wire.Reader(read_fd, wire.MOST_HELPER)
    while True:
        try:
            msg = wire.check(reader.read(), wire.WORKER_OPS)
        except wire.WireError:
            return
        start = time.monotonic()
        try:
            if msg["op"] == "i2c":
                data = bus.transfer(msg["address"], bytes.fromhex(msg["write"]), msg["read"])
                out = {"id": msg["id"], "ok": True, "data": data.hex(), "took": time.monotonic() - start}
            elif msg["op"] == "owned":
                out = {"id": msg["id"], "ok": True, "owned": [a for a in msg["addresses"] if bus.owned(a)]}
            else:                                           # scan: owned ("UU"), found, or an error, per address
                found = []
                for address in msg["addresses"]:
                    try:
                        if bus.owned(address):
                            found.append({"address": address, "state": "uu"})
                        elif bus.probe(address):
                            found.append({"address": address, "state": "found"})
                    except OSError:
                        found.append({"address": address, "state": "error"})
                out = {"id": msg["id"], "ok": True, "found": found, "took": time.monotonic() - start}
        except OSError as error:
            out = wire.failure(msg["id"], wire.reason_for_errno(error.errno))
            out["took"] = time.monotonic() - start
        except ValueError:
            out = wire.failure(msg["id"], "refused")
        wire.write_all(write_fd, wire.encode(out, wire.MOST_HELPER))


def main() -> None:
    """The worker's process: told the bus first (a device path, or a fake's description), then requests."""
    out_fd = os.dup(1)
    os.dup2(2, 1)
    reader = wire.Reader(0, wire.MOST_HELPER)
    try:
        first = reader.read(idle=10)
    except (wire.WireError, TimeoutError):
        return
    if isinstance(first.get("fake"), dict):
        from bongo.hardware.fake import FakeBus
        bus = FakeBus(first["fake"])
    elif isinstance(first.get("bus"), str) and first["bus"].startswith("/dev/i2c-"):
        from bongo.hardware.i2c import Bus
        try:
            bus = Bus(first["bus"])
        except OSError:
            return
    else:
        return
    _serve(bus, 0, out_fd)


# -- in the helper ----------------------------------------------------------------------------------------------------
class Worker:
    """The helper's side: start, ask, watch, kill. ``first``: what the worker is told first ({"bus": path} or
    {"fake": {...}})."""

    def __init__(self, first: dict, root: str, on_change=None):
        self.first, self.root = first, root
        self.on_change = on_change or (lambda: None)
        self.lock = threading.Lock()           # one transaction at a time on the bus
        self.proc = None
        self.asked = 0
        self.waiting: dict = {}                # id -> [event, reply]
        self.in_flight = None                  # (id, deadline) of the request on the bus now
        self.stuck_since = None                # a request ran past its time and hasn't come back
        self.timeouts = 0                      # in a row
        self.fails = 0                         # kills and crashes in a row
        self.rest_until = 0.0
        self.kills = 0
        self.restarts = 0
        self.closed = False
        self._watch = threading.Thread(target=self._watchdog, daemon=True, name="i2c-watchdog")
        self._watch.start()

    def _start(self):
        boot = f"import sys; sys.path.insert(0, {self.root!r}); from bongo.hardware.worker import main; main()"
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp"}
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", boot], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env=env, close_fds=True, cwd="/")
        self.restarts += 1
        wire.write_all(self.proc.stdin.fileno(), wire.encode(self.first, wire.MOST_HELPER))
        threading.Thread(target=self._read, args=(self.proc,), daemon=True, name="i2c-worker-replies").start()

    def _read(self, proc):
        reader = wire.Reader(proc.stdout.fileno(), wire.MOST_HELPER)
        while True:
            try:
                reply = wire.check_reply(reader.read())
            except (wire.WireError, TimeoutError, OSError, ValueError):
                break
            slot = self.waiting.pop(reply["id"], None)
            if self.in_flight and self.in_flight[0] == reply["id"]:
                self.in_flight = None
                if self.stuck_since is not None:   # (a late answer: the bus is free again; the answer is stale)
                    self.stuck_since = None
                    self.on_change()
            if slot is not None:
                slot[1] = reply
                slot[0].set()
        if proc is self.proc and not self.closed:   # it ended by itself
            self._ended("crashed")

    def _ended(self, why: str):
        self.fails += 1
        self.rest_until = time.monotonic() + START_REST[min(self.fails, len(START_REST)) - 1]
        self.in_flight, self.stuck_since = None, None
        for slot in list(self.waiting.values()):
            slot[0].set()
        self.waiting.clear()
        log.warning("hardware: the I2C worker %s; it starts again in a moment", why)
        self.on_change()

    def kill(self, why: str = "was stuck, so it was stopped"):
        proc = self.proc
        self.proc = None
        if proc is not None:
            self.kills += 1
            try:
                proc.send_signal(signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:   # (still in the kernel: it goes when the transaction does)
                pass
        self.timeouts = 0
        self._ended(why)

    def _watchdog(self):
        while not self.closed:
            time.sleep(0.1)
            flight = self.in_flight
            if flight and self.stuck_since is not None and time.monotonic() > flight[1] + STUCK_KILL:
                self.kill()

    @property
    def stuck(self) -> bool:
        return self.stuck_since is not None

    def call(self, msg: dict, timeout: float, wait: float | None = None) -> dict:
        """Send one request and wait up to ``timeout`` s. Busy if the worker is stuck or resting; Failed("timed out").
        ``wait``: how long to wait for the bus while another transaction is on it (``timeout`` if not given)."""
        if self.closed or self.stuck or time.monotonic() < self.rest_until:
            raise Busy()
        if not self.lock.acquire(timeout=max(0.0, timeout if wait is None else wait)):
            raise Busy()
        try:
            if self.stuck:
                raise Busy()
            if self.proc is None or self.proc.poll() is not None:
                if time.monotonic() < self.rest_until:
                    raise Busy()
                try:
                    self._start()
                except OSError:
                    self._ended("couldn't start")
                    raise Busy() from None
            self.asked += 1
            msg = {**msg, "id": self.asked}
            slot = [threading.Event(), None]
            self.waiting[self.asked] = slot
            deadline = time.monotonic() + timeout
            self.in_flight = (self.asked, deadline)
            try:
                wire.write_all(self.proc.stdin.fileno(), wire.encode(msg, wire.MOST_HELPER), within=timeout)
            except (OSError, TimeoutError):
                self.waiting.pop(self.asked, None)
                self.kill("couldn't be reached, so it was stopped")
                raise Busy() from None
            if not slot[0].wait(timeout) or slot[1] is None:
                if slot[1] is None and self.in_flight and self.in_flight[0] == msg["id"]:
                    self.waiting.pop(msg["id"], None)
                    self.stuck_since = time.monotonic()
                    self.timeouts += 1
                    self.on_change()
                    if self.timeouts >= KILL_AFTER:
                        self.kill(f"timed out {KILL_AFTER} times in a row, so it was stopped")
                    raise Failed("timed out")
                raise Busy()
            self.timeouts = 0
            self.fails = 0
            return slot[1]
        finally:
            self.lock.release()

    def close(self):
        self.closed = True
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
