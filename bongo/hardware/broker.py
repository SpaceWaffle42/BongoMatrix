"""The display's side of hardware (design: hardware-scoping.md, sections 3, 4 and 6): ``Supervisor`` starts the jailed
helper and keeps it going, and ``Broker`` is what modules talk to.

- **The helper is never fatal.** If it can't start or keeps ending, the panel plays on: the box says "Hardware
  unavailable: <reason>", modules are told "hardware unavailable", and it is tried again after rests that grow, as a
  module's background task is (``BACKOFF``).
- **Grants come only from ``abilities.raw_granted``** (the second tick's record) and the owner's assignments
  (``abilities.STORE.assignments()``), and every one is checked again at each configure: the panel's wiring, the SPI
  state (read here, as root, from the real /sys, and passed to the helper, which never reads it), the address the
  module listed, and that nothing is given twice. The helper checks all of it once more.
- **The broker maps a module's user straight to the module**, and fails closed when users aren't enforced (a
  computer, the tests): then nothing is let through unless the fake bus is in use.
- **The limits:** 32 bytes written and 64 read per transaction, 5 transactions a second, 1 s per call, 10 % of bus
  time over 10 s per module and 25 % for all modules together, one request in flight per module, and a module that
  keeps wedging the bus gets no raw access for 30 minutes. The shared sensors' own bus time counts in the 25 % too,
  and they are never refused for it (known-kind reads go first: the modules get what is left; the helper also holds
  a module's request back while a round of readings is on the bus). A request turned away for its share or for the
  budget is remembered for ``WINDOW`` seconds, for the box ("waiting its turn").
- **Level 1 (the known kinds):** the owner's shared sensors (``abilities.SENSORS``) are told to the helper with the
  grants and read every ``READ_EVERY`` seconds, outside the modules' budgets (known-kind reads go first); which sensor
  each module reads for each kind is ``abilities.reading_routes``. A button's press comes from the helper already
  debounced and goes to ``Broker.on_press`` (the owner's "Test the button" first: ``service``).

Imported only while Settings > Device > Hardware is on.
"""
from __future__ import annotations

import collections
import logging
import os
import socket
import struct
import threading
import time
from pathlib import Path

from bongo.hardware import grants as grant_rules, rules, wire

log = logging.getLogger("bongo.hardware")

BACKOFF = (5, 30, 300, 300, 1800)    # s before starting the helper again after 1, 2, 3... failures in a row
STEADY = 600                         # s up that counts as having started well (the failures are forgotten)
START_WAIT = 15.0                    # s for a new helper to say it is ready
CHECK_EVERY = 5.0                    # s between looks at what is given (a configure when it has changed)
DEVICES = ("gpiochip0", "i2c-1")     # the device files the helper is given (when they are there)
UNCHECKED = "the bus couldn't be checked"   # (the helper's refusal when its "UU" check failed: not kept)
READ_EVERY = 10.0                    # s between readings of the shared sensors
READ_WAIT = 10.0                     # s for one round of readings (BH1750: 180 ms; the rest far less)

MOST_WRITE, MOST_READ = 32, 64       # bytes per transaction
RATE = 5                             # I2C transactions a second, per module
GPIO_RATE = 20                       # GPIO requests a second, per module
CALL = 1.0                           # s for one call, at most
WINDOW = 10.0                        # s over which bus time is counted
SHARE = 0.10                         # of bus time, per module...
BUDGET = 0.25                        # ...and for all modules together
WEDGES = 3                           # timeouts within WEDGE_WINDOW that bar a module from raw access...
WEDGE_WINDOW = 600.0
BAR = 1800.0                         # ...for 30 minutes
EDGES_KEPT = 64                      # per pin
HELLO_WAIT = 5.0                     # s for a module's first message
IDLE = 600.0                         # s a module's connection may say nothing before it is closed
MOST_CONNECTIONS = 4                 # per module, and per peer user before it has said who it is
MOST_ALL = 32                        # connections for all modules together
MIN_CALL = 0.05                      # s: a call's timeout is never shorter (a tiny one would look like a wedged bus)
MOST_LINES = 20                      # of the helper's own output logged every 10 s


def device_problem(devices: dict) -> str | None:
    """Why the helper can't use the device files it would be given, or None. A node only root's group may open
    (group 0) is never given to the helper, so it is reported rather than silently left out."""
    for name, path in sorted(devices.items()):
        try:
            if os.stat(path).st_gid == 0:
                return (f"/dev/{name} can only be opened by root's group; give it a group of its own "
                        f"(Raspberry Pi OS uses \"{'i2c' if name.startswith('i2c') else 'gpio'}\")")
        except OSError:
            continue
    return None


def in_docker() -> bool:
    return os.path.exists("/.dockerenv")


class Supervisor:
    """Starts the helper and keeps it going (never fatal). ``config``: the saved config, read when needed. ``fake``:
    the fake bus and chip, if in use."""

    def __init__(self, config, fake: dict | None = None, enforced: bool | None = None, on_push=None, on_configured=None,
                 configure: bool = True, problem: str | None = None):
        from bongo.sandbox import jail
        self.jail = jail
        self.config = config
        self.fake = fake
        self.enforced = jail.can_shut_in() if enforced is None else enforced
        self.on_push = on_push or (lambda msg: None)
        self.on_configured = on_configured or (lambda reply: None)
        self.on_bus_time = lambda took: None   # (the shared sensors' bus time: the broker counts it in the global budget)
        self.state, self.reason = "starting", ""
        self.ready: dict = {}
        self.bus = "ok"
        self.fails = 0
        self.starts = 0
        self.proc = None
        self.lock = threading.Lock()          # writing to the helper
        self.waiting: dict = {}
        self.asked = 0
        self.stopped = threading.Event()
        self.changed = threading.Event()
        self.signature = None
        self.refused: list = []
        self.sensors: list = []                # the shared sensors told to the helper ({"id", "driver", "address"})
        self.sensors_refused: list = []        # [{"id", "reason"}]
        self.routes: dict = {}                 # module -> {kind: sensor id} (abilities.reading_routes)
        self.readings: dict = {}               # sensor id -> {"ok", "values", "reason", "good_at", "tried_at"} (monotonic)
        self.read_now = threading.Event()
        self.thread = None
        self.configures = configure            # (the selftest's own helper is given nothing)
        self.problem = problem                 # why the helper must not start at all (the fake bus file can't be used)

    # -- the helper's life ---------------------------------------------------------------------------------------
    def start(self) -> "Supervisor":
        self.thread = threading.Thread(target=self._run, daemon=True, name="hardware-helper")
        self.thread.start()
        return self

    def _unavailable(self, why: str) -> None:
        if (self.state, self.reason) != ("unavailable", why):
            log.warning("hardware unavailable: %s (the panel keeps playing; it is tried again later)", why)
        self.state, self.reason = "unavailable", why

    def _devices(self) -> tuple[dict, str | None]:
        if self.problem:
            return {}, self.problem
        if self.fake is not None:
            return {}, None
        if not self.enforced:
            return {}, "hardware access can't be shut in here (the display isn't running as root)"
        devices = self.jail.helper_devices(DEVICES)
        if not devices:
            return {}, "no GPIO chip or I2C bus was found" + (" in this container" if in_docker() else "")
        return devices, device_problem(devices)

    def _run(self) -> None:
        while not self.stopped.is_set():
            began = time.monotonic()
            try:
                self._launch()
                self._serve()
            except Exception as error:  # noqa: BLE001 - never fatal: the panel plays on
                if not self.stopped.is_set():                 # (switched off meanwhile: it stays "stopped", unsaid)
                    self._unavailable(str(error)[:200] or type(error).__name__)
            finally:
                self._end()
            if self.stopped.is_set():
                return
            if time.monotonic() - began > STEADY:
                self.fails = 0
            self.fails += 1
            if self.state != "unavailable":
                self._unavailable("the hardware helper stopped")
            self.stopped.wait(BACKOFF[min(self.fails, len(BACKOFF)) - 1])

    def _launch(self) -> None:
        devices, why = self._devices()
        if why:
            raise RuntimeError(why)
        if self.stopped.is_set():                                 # (switched off already: a newer one may be running)
            raise RuntimeError("stopped")
        if self.configures:                                       # (the selftest's own leaves the display's alone)
            self.jail.kill_user(self.jail.HELPER_UID)             # anything left of an earlier run
        stage = self.jail.run_dir() / "stage-hardware-helper"
        if self.jail.can_shut_in():
            stage.mkdir(mode=0o700, exist_ok=True)
        spec = {"id": "hardware-helper", "kind": "helper", "uid": self.jail.HELPER_UID, "net": "none",
                "stage": str(stage), "devices": devices, **({"fake": self.fake} if self.fake is not None else {})}
        if self.state != "unavailable":                         # (tried again: it stays "unavailable" until it is ready)
            self.state = "starting"
        self.proc = self.jail.spawn(spec)
        self.starts += 1
        if self.stopped.is_set():                               # (switched off while it was being started: ended
            raise RuntimeError("stopped")                       # here, never left running beside a newer one)
        threading.Thread(target=self._log, args=(self.proc,), daemon=True, name="hardware-helper-log").start()
        reader = wire.Reader(self.proc.stdout.fileno(), wire.MOST_HELPER)
        try:
            first = wire.check_push(reader.read(idle=START_WAIT))
        except (wire.WireError, TimeoutError, OSError) as error:
            raise RuntimeError("the hardware helper didn't start" + (f" ({error})" if str(error) else "")) from None
        if first["op"] != "ready":
            raise RuntimeError("the hardware helper didn't start")
        self.ready = first
        self.reader = reader
        self.state, self.reason = "running", ""
        if self.fails:
            log.info("hardware: the helper is running again")
        self.signature = None
        if self.configures:
            threading.Thread(target=self._keep_configured, args=(self.proc,), daemon=True, name="hardware-configure").start()
            threading.Thread(target=self._keep_reading, args=(self.proc,), daemon=True, name="hardware-readings").start()

    def _log(self, proc) -> None:
        """What the helper prints, a line at a time: a line is read 4 KB at most (the rest of a longer one comes as
        more lines), and at most ``MOST_LINES`` lines are logged every 10 s (as a module's: ``remote.Child._log``)."""
        window, count = time.monotonic(), 0
        while True:
            try:
                line = proc.stderr.readline(4096)
            except (OSError, ValueError):
                return
            if not line:
                return
            if time.monotonic() - window > 10:
                window, count = time.monotonic(), 0
            count += 1
            if count <= MOST_LINES:
                log.info("[hardware helper] %s", line.decode("utf-8", "replace").rstrip()[:300])
            elif count == MOST_LINES + 1:
                log.info("[hardware helper] (more output skipped)")

    def _serve(self) -> None:
        """Read the helper's replies and pushes until it ends."""
        while not self.stopped.is_set():
            try:
                msg = self.reader.read()
            except (wire.WireError, OSError, TimeoutError):
                return
            try:
                if "op" in msg:
                    msg = wire.check_push(msg)
                    if msg["op"] == "health":
                        self.bus = msg["bus"]
                        if msg["bus"] == "stuck":
                            log.warning("hardware: the I2C bus seems stuck: check the wiring")
                    self.on_push(msg)
                    continue
                reply = wire.check_reply(wire.clean_readings(msg))   # (a bad reading is that sensor's, never the helper's end)
            except wire.WireError as error:
                log.warning("hardware: the helper sent something it shouldn't (%s); it is stopped", error)
                return
            slot = self.waiting.pop(reply["id"], None)
            if slot is not None:                                   # (none: a stale reply, dropped)
                slot[1] = reply
                slot[0].set()

    def _end(self) -> None:
        proc, self.proc = self.proc, None
        for slot in list(self.waiting.values()):
            slot[0].set()
        self.waiting.clear()
        now = time.monotonic()
        for sensor_id, had in list(self.readings.items()):   # (nothing is read while it is down: never "ok" meanwhile)
            if had.get("ok") is not False:
                self.readings[sensor_id] = {**had, "ok": False, "tried_at": now, "reason": "unavailable"}
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
            # (once stopped, ``stop`` has done this itself: a stopped supervisor's thread that ends late must not
            # end the helper of the one that took its place, which runs as the same user)
            if self.configures and not self.stopped.is_set():
                self.jail.kill_user(self.jail.HELPER_UID)

    def stop(self) -> None:
        self.stopped.set()
        launched = self.proc is not None or self.thread is not None
        self._end()
        if self.configures and launched:
            self.jail.kill_user(self.jail.HELPER_UID)
        self.state, self.reason = "stopped", ""

    # -- asking the helper ---------------------------------------------------------------------------------------
    def ask(self, msg: dict, wait: float) -> dict:
        """One request to the helper: its reply, or a failure ("unavailable" when it isn't running or doesn't answer)."""
        proc = self.proc
        if proc is None or self.state != "running":
            return wire.failure(0, "unavailable")
        with self.lock:
            self.asked = self.asked % (2 ** 31 - 2) + 1
            msg = wire.check({**msg, "id": self.asked}, wire.BROKER_OPS)
            slot = [threading.Event(), None]
            self.waiting[msg["id"]] = slot
            try:
                wire.write_all(proc.stdin.fileno(), wire.encode(msg, wire.MOST_HELPER))
            except (OSError, TimeoutError, ValueError):
                self.waiting.pop(msg["id"], None)
                return wire.failure(msg["id"], "unavailable")
        if not slot[0].wait(wait) or slot[1] is None:
            self.waiting.pop(msg["id"], None)
            return wire.failure(msg["id"], "unavailable")
        return slot[1]

    # -- what is given --------------------------------------------------------------------------------------------
    def wanted(self) -> tuple[list, list, dict, str]:
        """(grants, refused before the helper is asked, the panel, the SPI state), checked again now."""
        config = self.config() or {}
        panel = config.get("panel") if isinstance(config.get("panel"), dict) else {}
        spi = rules.spi_state(rules.read_overlay_facts())          # (as root, the real /sys: never by the helper)
        grants, refused = build_grants()
        good, bad = grant_rules.check(grants, panel, spi)
        return good, refused + bad, panel, spi

    def configure(self, force: bool = False) -> dict | None:
        good, refused, panel, spi = self.wanted()
        sensors, routes = shared_sensors()
        self.routes = routes
        signature = repr((good, refused, sensors, panel.get("hardware_mapping"), panel.get("rows"), panel.get("parallel"), spi))
        if not force and signature == self.signature:
            return None
        reply = self.ask({"op": "configure", "panel": {k: panel.get(k) for k in ("hardware_mapping", "rows", "parallel")},
                          "spi": spi, "grants": good, "sensors": sensors}, 10.0)
        if reply.get("ok"):
            transient = any(r.get("reason") == UNCHECKED for r in reply.get("refused", []) + reply.get("sensors_refused", []))
            self.signature = None if transient else signature   # (the bus couldn't be checked: asked again at the next look)
            self.refused = refused + reply.get("refused", [])
            self.sensors_refused = list(reply.get("sensors_refused", []))
            refused_ids = {r["id"] for r in self.sensors_refused}
            if [s["id"] for s in sensors if s["id"] not in refused_ids] != [s["id"] for s in self.sensors]:
                self.read_now.set()                               # (a sensor set up just now: read it at once)
            was = {s["id"]: (s["driver"], s["address"]) for s in self.sensors}
            self.sensors = [s for s in sensors if s["id"] not in refused_ids]
            now = {s["id"]: (s["driver"], s["address"]) for s in self.sensors}
            # (a sensor gone, or another chip under the same id: what was read of it is forgotten)
            self.readings = {k: v for k, v in self.readings.items() if k in now and was.get(k) == now[k]}
            for r in self.refused:
                log.info("hardware: %s's %s isn't given: %s", r["owner"], r["name"], r["reason"])
            for r in self.sensors_refused:
                log.info("hardware: the shared sensor %s isn't read: %s", r["id"], r["reason"])
            self.on_configured({**reply, "grants": good, "refused": self.refused})
        return reply

    def read_sensors(self) -> None:
        """One round of readings of the shared sensors (none set up: nothing is asked)."""
        if not self.sensors:
            return
        reply = self.ask({"op": "readings"}, READ_WAIT)
        now = time.monotonic()
        if reply.get("took"):
            self.on_bus_time(min(float(reply["took"]), READ_WAIT))
        if not reply.get("ok"):
            for s in self.sensors:
                had = self.readings.get(s["id"]) or {}
                self.readings[s["id"]] = {**had, "ok": False, "values": had.get("values", {}), "tried_at": now,
                                          "reason": reply.get("reason", "unavailable")}
            return
        for sensor_id, got in reply.get("readings", {}).items():
            had = self.readings.get(sensor_id) or {}
            if got["ok"]:
                self.readings[sensor_id] = {"ok": True, "values": dict(got["values"]), "good_at": now, "tried_at": now}
            else:   # (the values last read stay for the box, marked; a module is told the read failed)
                self.readings[sensor_id] = {**had, "ok": False, "values": had.get("values", {}), "tried_at": now,
                                            "reason": got.get("reason", "unavailable")}

    def _keep_reading(self, proc) -> None:
        while not self.stopped.is_set() and self.proc is proc:
            try:
                self.read_sensors()
            except Exception:  # noqa: BLE001
                log.warning("hardware: couldn't read the shared sensors", exc_info=True)
            self.read_now.wait(READ_EVERY)
            self.read_now.clear()

    def _keep_configured(self, proc) -> None:
        while not self.stopped.is_set() and self.proc is proc:
            try:
                self.configure()
            except Exception:  # noqa: BLE001
                log.warning("hardware: couldn't check what is given to modules", exc_info=True)
            self.changed.wait(CHECK_EVERY)
            self.changed.clear()


def shared_sensors() -> tuple[list, dict]:
    """(the owner's shared sensors as the helper takes them, which sensor each module reads for each kind)."""
    from bongo import abilities
    sensors = abilities.SENSORS.all()
    return ([{"id": s["id"], "driver": s["driver"], "address": rules.parse_address(s["address"])} for s in sensors],
            abilities.reading_routes(sensors))


def build_grants() -> tuple[list, list]:
    """Every pin and address given to an installed module, as grants: raw devices only if the owner ticked the second
    tick for them (``abilities.raw_granted``), an address only if the module listed it, and a pin with the pull and
    edges its manifest asks for. ([grants], [{"owner", "name", "reason"}])."""
    from bongo import abilities, addons
    installed = addons.installed()
    grants, refused = [], []
    shared = {rules.parse_address(s["address"]): s["name"] for s in abilities.SENSORS.all()}
    for a in abilities.STORE.assignments():
        info = installed.get(a["module"]) or {}
        hw = (info.get("abilities") or {}).get("hardware") or {}
        name, kind = a["name"], a["kind"]
        if kind in ("gpio_in", "i2c") and name not in abilities.raw_granted(info):
            refused.append({"owner": a["module"], "name": name, "reason": "direct access wasn't agreed to"})
            continue
        if kind == "i2c":
            device = next((d for d in hw.get("i2c", []) if d.get("name") == name), None)
            try:
                address = rules.parse_address(a.get("address"))
                listed = {rules.parse_address(x) for x in (device or {}).get("addresses", [])}
            except ValueError:
                address, listed = None, set()
            if address is None or address not in listed:
                refused.append({"owner": a["module"], "name": name, "reason": "not an address the module listed"})
                continue
            if address in shared:                    # (exclusive: a shared sensor's address is never given raw)
                refused.append({"owner": a["module"], "name": name, "reason": f"0x{address:02X} is the shared sensor "
                                f"{shared[address][:40]}"})
                continue
            grants.append({"owner": a["module"], "name": name, "kind": "i2c", "address": address})
        else:
            device = next((d for d in hw.get("gpio_in" if kind == "gpio_in" else "buttons", []) if d.get("name") == name), {})
            grants.append({"owner": a["module"], "name": name, "kind": kind, "pin": a.get("pin"),
                           "pull": device.get("pull", "up") if kind == "gpio_in" else "up",
                           "edges": device.get("edges", "both") if kind == "gpio_in" else "both"})
    return grants, refused


class _Account:
    """One module's use of the bus."""

    def __init__(self):
        self.lock = threading.Lock()          # one request in flight
        self.calls = collections.deque()      # monotonic s of recent I2C transactions
        self.gpio_calls = collections.deque()
        self.bus_time = collections.deque()   # (monotonic s, seconds of bus time)
        self.wedges = collections.deque()
        self.paused_until = 0.0
        self.edges: dict = {}                 # name -> deque of {"edge", "at"}
        self.muted: dict = {}                 # name -> monotonic s
        self.connections = 0


def _recent(queue, window: float, now: float) -> None:
    while queue and now - (queue[0][0] if isinstance(queue[0], tuple) else queue[0]) > window:
        queue.popleft()


class Broker:
    """What modules talk to, through a Unix socket bound into their jails."""

    def __init__(self, supervisor: Supervisor, path: Path, enforced: bool | None = None, say=None):
        self.supervisor = supervisor
        self.path = Path(path)
        self.enforced = supervisor.enforced if enforced is None else enforced
        self.say = say or _say
        self.fake = supervisor.fake is not None
        self.lock = threading.Lock()
        self.grants: dict = {}                # module -> {name: grant}
        self.by_pin: dict = {}                # pin -> (module, name, kind)
        self.accounts: dict = {}
        self.global_time = collections.deque()
        self.server = None
        self.open_by_uid: dict = {}           # peer user -> connections open (counted before it says who it is)
        self.open_all = 0
        self.on_press = lambda module, name: None   # a button's press (``service`` routes it)
        self.answered: dict = {}              # (module, name) -> the last direct I2C request's outcome: True / False
        self.waited: dict = {}                # (module, name) -> (monotonic s, "share" | "budget"): turned away to share the bus
        supervisor.on_push = self.pushed
        supervisor.on_configured = self.configured
        supervisor.on_bus_time = self.sensors_used

    def sensors_used(self, took: float) -> None:
        """The shared sensors' bus time (a round of readings): counted in the global budget, never refused."""
        now = time.monotonic()
        with self.lock:
            _recent(self.global_time, WINDOW, now)
            self.global_time.append((now, max(0.0, float(took))))

    def waiting_turn(self, module: str, name: str, now: float | None = None) -> str | None:
        """"share" or "budget" if the module's device was turned away to share the bus within the last ``WINDOW`` s."""
        got = self.waited.get((module, name))
        now = time.monotonic() if now is None else now
        return got[1] if got and now - got[0] < WINDOW else None

    # -- from the helper ------------------------------------------------------------------------------------------
    def configured(self, reply: dict) -> None:
        active = {(a["owner"], a["name"]) for a in reply.get("active", [])}
        grants, by_pin = {}, {}
        for g in reply.get("grants", []):
            if (g["owner"], g["name"]) not in active:
                continue
            grants.setdefault(g["owner"], {})[g["name"]] = g
            if g["kind"] != "i2c":
                by_pin[g["pin"]] = (g["owner"], g["name"], g["kind"])
        with self.lock:
            self.grants, self.by_pin = grants, by_pin
            for owner, account in self.accounts.items():     # (edges of an input no longer given are forgotten)
                kept = {n for n, g in grants.get(owner, {}).items() if g["kind"] == "gpio_in"}
                for name in [n for n in account.edges if n not in kept]:
                    del account.edges[name]

    def pushed(self, msg: dict) -> None:
        if msg["op"] == "press":
            with self.lock:
                owner = self.by_pin.get(msg["pin"])
            if owner is not None and owner[2] == "button":
                try:
                    self.on_press(owner[0], owner[1])
                except Exception:  # noqa: BLE001 - a press that can't be passed on is dropped
                    log.warning("hardware: a press of %s's %s couldn't be passed on", owner[0], owner[1], exc_info=True)
            return
        if msg["op"] not in ("edge", "noisy"):
            return
        with self.lock:
            owner = self.by_pin.get(msg["pin"])
            if owner is None or owner[2] != "gpio_in":           # (a button's edges come as presses)
                return
            account = self.accounts.setdefault(owner[0], _Account())
            if msg["op"] == "noisy":
                account.muted[owner[1]] = time.monotonic() + msg["for"]
                account.edges.pop(owner[1], None)
                return
            queue = account.edges.setdefault(owner[1], collections.deque(maxlen=EDGES_KEPT))
            queue.append({"edge": msg["edge"], "at": time.monotonic() - msg["ago"]})

    def has_grants(self, module_id: str) -> bool:
        with self.lock:
            return bool(self.grants.get(module_id))

    def paused(self, module_id: str) -> bool:
        account = self.accounts.get(module_id)
        return bool(account and account.paused_until > time.monotonic())

    # -- the socket -----------------------------------------------------------------------------------------------
    def start(self) -> "Broker":
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self.path))
        os.chmod(self.path, 0o666)                # any child can knock; it is let in by its user (below)
        server.listen(32)
        self.server = server
        threading.Thread(target=self._accept, daemon=True, name="hardware-broker").start()
        return self

    def stop(self) -> None:
        server, self.server = self.server, None
        if server is not None:
            try:                                  # (wakes the accept thread: close alone leaves it blocked, and the
                server.shutdown(socket.SHUT_RDWR)  # listening socket alive, for every time Hardware is switched off)
            except OSError:
                pass
            try:
                server.close()
            except OSError:
                pass
        try:
            self.path.unlink()
        except OSError:
            pass

    def _accept(self) -> None:
        while self.server is not None:
            try:
                client, _ = self.server.accept()
            except OSError:
                if self.server is None:
                    return
                time.sleep(0.5)
                continue
            try:
                uid = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
            except OSError:
                client.close()
                continue
            with self.lock:                       # too many at once: turned away before any thread is started
                if self.open_all >= MOST_ALL or self.open_by_uid.get(uid, 0) >= MOST_CONNECTIONS:
                    client.close()
                    continue
                self.open_all += 1
                self.open_by_uid[uid] = self.open_by_uid.get(uid, 0) + 1
            try:
                threading.Thread(target=self._handle, args=(client, uid), daemon=True).start()
            except RuntimeError:                  # (no room for another thread: turned away, the count put back)
                client.close()
                self._closed(uid)

    def _closed(self, uid: int) -> None:
        with self.lock:
            self.open_all -= 1
            self.open_by_uid[uid] -= 1
            if not self.open_by_uid[uid]:
                del self.open_by_uid[uid]

    def who(self, uid: int, claimed: str) -> str | None:
        """The module behind a connection, or None (fail closed). Where users are enforced, the peer's user IS the
        module, whatever it claims; where they aren't, nothing is let through unless the fake bus is in use."""
        if self.enforced:
            from bongo import addons
            mine = [k for k, info in addons.installed().items() if isinstance(info, dict) and info.get("uid") == uid]
            return mine[0] if len(mine) == 1 and mine[0] == claimed else None
        return claimed if self.fake else None

    def _handle(self, client, uid: int) -> None:
        account = None
        try:
            reader = wire.Reader(client.fileno(), wire.MOST_MODULE)
            hello = wire.check(reader.read(idle=HELLO_WAIT), wire.MODULE_OPS)
            module = self.who(uid, hello["module"]) if hello["op"] == "hello" else None
            if module is None:
                self._reply(client, wire.failure(hello["id"], "refused"))
                return
            with self.lock:
                account = self.accounts.setdefault(module, _Account())
                if account.connections >= MOST_CONNECTIONS:
                    account = None
                else:
                    account.connections += 1
            if account is None:
                self._reply(client, wire.failure(hello["id"], "too fast"))
                return
            self._reply(client, {"id": hello["id"], "ok": True})
            while True:
                msg = wire.check(reader.read(idle=IDLE), wire.MODULE_OPS)
                if msg["op"] == "hello":
                    raise wire.WireError("said hello twice")
                self._reply(client, self.handle(module, msg))
        except (wire.WireError, OSError, TimeoutError, ValueError):
            pass
        finally:
            if account is not None:
                with self.lock:
                    account.connections -= 1
            client.close()
            self._closed(uid)

    @staticmethod
    def _reply(client, reply: dict) -> None:
        wire.write_all(client.fileno(), wire.encode(reply, wire.MOST_MODULE * 4))

    # -- a module's request -----------------------------------------------------------------------------------------
    def handle(self, module: str, msg: dict) -> dict:
        """One request from ``module`` (its own names only): the reply it gets."""
        with self.lock:
            account = self.accounts.setdefault(module, _Account())
            grant = (self.grants.get(module) or {}).get(msg.get("dev") or msg.get("pin"))
        if self.supervisor.state != "running":
            return wire.failure(msg["id"], "unavailable")
        if not account.lock.acquire(blocking=False):
            return wire.failure(msg["id"], "one at a time")
        try:
            if msg["op"] == "i2c":
                return self._i2c(module, account, grant, msg)
            return self._gpio(module, account, grant, msg)
        finally:
            account.lock.release()

    def _i2c(self, module: str, account: _Account, grant, msg: dict) -> dict:
        now = time.monotonic()
        if account.paused_until > now:
            return wire.failure(msg["id"], "paused")
        if grant is None or grant["kind"] != "i2c":
            return wire.failure(msg["id"], "refused")
        if len(msg["write"]) > 2 * MOST_WRITE or msg["read"] > MOST_READ:
            return wire.failure(msg["id"], "too big")
        if not msg["write"] and not msg["read"]:
            return wire.failure(msg["id"], "refused")
        _recent(account.calls, 1.0, now)
        _recent(account.bus_time, WINDOW, now)
        with self.lock:
            _recent(self.global_time, WINDOW, now)
            used_all = sum(t for _, t in self.global_time)
        if len(account.calls) >= RATE:
            return wire.failure(msg["id"], "too fast")
        if sum(t for _, t in account.bus_time) >= SHARE * WINDOW:
            self.waited[(module, grant["name"])] = (now, "share")
            return wire.failure(msg["id"], "too fast")
        if used_all >= BUDGET * WINDOW:        # (the shared sensors' reads are in it, and are never refused: they go first)
            self.waited[(module, grant["name"])] = (now, "budget")
            return wire.failure(msg["id"], "busy")
        account.calls.append(now)
        timeout = max(MIN_CALL, min(CALL, float(msg["timeout"]) or CALL))
        reply = self.supervisor.ask({"op": "i2c", "owner": module, "address": grant["address"], "write": msg["write"],
                                     "read": msg["read"], "timeout": timeout}, timeout + 1.0)
        took = min(float(reply.get("took", 0.0)), CALL)
        done = time.monotonic()
        account.bus_time.append((done, took))
        with self.lock:
            self.global_time.append((done, took))
        if reply.get("reason") == "timed out":
            account.wedges.append(done)
            _recent(account.wedges, WEDGE_WINDOW, done)
            if len(account.wedges) >= WEDGES:
                account.paused_until = done + BAR
                account.wedges.clear()
                log.warning("hardware: %s kept the I2C bus busy; its direct access is paused for 30 minutes", module)
                self.say(module, "Direct access paused for 30 minutes: it kept the I2C bus busy")
        out = {"id": msg["id"], "ok": bool(reply.get("ok"))}
        if out["ok"]:
            out["data"] = reply.get("data", "")
        else:
            out["reason"] = reply.get("reason", "unavailable")
        if out["ok"] or out["reason"] in ("no answer", "timed out"):
            self.answered[(module, grant["name"])] = out["ok"]       # (the box: "answering" or not)
        if out["ok"]:
            self.waited.pop((module, grant["name"]), None)
        return out

    def _gpio(self, module: str, account: _Account, grant, msg: dict) -> dict:
        now = time.monotonic()
        if account.paused_until > now:                       # (the 30-minute bar is on all its direct access)
            return wire.failure(msg["id"], "paused")
        if grant is None or grant["kind"] != "gpio_in":
            return wire.failure(msg["id"], "refused")
        _recent(account.gpio_calls, 1.0, now)
        if len(account.gpio_calls) >= GPIO_RATE:
            return wire.failure(msg["id"], "too fast")
        account.gpio_calls.append(now)
        if account.muted.get(grant["name"], 0) > now:
            return wire.failure(msg["id"], "too noisy")
        if msg["op"] == "gpio_value":
            reply = self.supervisor.ask({"op": "gpio_value", "owner": module, "pin": grant["pin"]}, CALL)
            out = {"id": msg["id"], "ok": bool(reply.get("ok"))}
            if out["ok"]:
                out["value"] = reply.get("value", 0)
            else:
                out["reason"] = reply.get("reason", "unavailable")
            return out
        with self.lock:
            queue = account.edges.pop(grant["name"], ())
        return {"id": msg["id"], "ok": True,
                "events": [{"edge": e["edge"], "ago": max(0.0, min(3600.0, now - e["at"]))} for e in queue]}


def _say(module_id: str, text: str) -> None:
    from bongo.abilities import STORE
    STORE.say(module_id, text, ok=False, by="matrix")
