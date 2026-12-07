"""The Matrix's side of an imported module: a ``Module`` like any other (the playlist, the dashboard and
the player use it the usual way) whose styles ask the module's child process for every frame.

The module is described once, at install, and that description is kept (``addons.py``), so listing it,
checking its settings and showing its form never run its code. A child starts the first time one of its
screens does (playing, or a preview), and stops when the module is switched off or removed.
A child that hangs or crashes is stopped; its screen hands over to the next one, and the next screen of
that module starts it again (unless it keeps crashing: then it's left for a few minutes).
"""
from __future__ import annotations

import logging
import os
import select
import sys
import threading
import time
import weakref
from pathlib import Path

from PIL import Image

from bongo import standins  # noqa: F401  (on import: no log line carries a secret, whatever a module prints)
from bongo.module import Module, Style
from bongo.sandbox import jail, modlog, wire
from bongo.sandbox.host import MARK, WITHHELD

log = logging.getLogger("bongo.modules")   # (lines about no one module; each module's own: modlog.logger, its id as source)

START_WAIT = 20.0     # s for a child to start and load its module
CREATE_WAIT = 10.0    # s for a screen's setup
FRAME_WAIT = 2.0      # s for one frame
CRASHES = 3           # crashes within REST: left alone for REST
REST = 5 * 60


class ChildError(Exception):
    pass


class Busy(ChildError):
    """Another screen of the same module (a preview being set up, say) has its child just now: nothing is wrong."""


CREATE_LOCK_WAIT = 1.0  # s a screen's start waits for its child's lock; busy longer, the screen finishes
FRAME_LOCK_WAIT = 0.25  # s a frame waits for its child; busy longer, the screen keeps its last frame
STAY_QUIET = 5.0        # s without a frame of its own (its child busy with another screen) before a screen that said
                        # it was live (Style.stay) is no longer kept on the panel for it
IDLE = 10 * 60          # s with only previews asking and none for this long: the child is stopped (started again
                        # when next needed)
PANEL_IDLE = 30 * 60    # ...and one that has had a screen on the panel, this long after its last frame: round a
                        # playlist it's asked again long before (a cold start each time would hold the panel up),
                        # but taken out of the playlist it doesn't go on running, and using the network, for ever
WATCH_EVERY = 5         # s between looks at each child's memory and when it was last asked for anything


class _Reader:
    """Reads a child's stdout with a deadline (a hung module mustn't hang the panel)."""

    def __init__(self, fd: int):
        self.fd, self.deadline = fd, None

    def read(self, n: int) -> bytes:
        left = None if self.deadline is None else self.deadline - time.monotonic()
        if left is not None and left <= 0 or not select.select([self.fd], [], [], left)[0]:
            raise TimeoutError("the module took too long")
        return os.read(self.fd, n)


class _Writer:
    """Writes to a child's stdin with the same deadline (a module that stops reading mustn't hang it either)."""

    def __init__(self, fd: int, reader: _Reader):
        self.fd, self.reader = fd, reader
        os.set_blocking(fd, False)

    def write(self, data: bytes):
        view = memoryview(data)
        while view:
            left = None if self.reader.deadline is None else self.reader.deadline - time.monotonic()
            if left is not None and left <= 0 or not select.select([], [self.fd], [], left)[1]:
                raise TimeoutError("the module stopped listening")
            try:
                view = view[os.write(self.fd, view):]
            except BlockingIOError:
                continue

    def flush(self):
        pass


MOST_LINES = modlog.MOST_LINES   # lines of a module's own output logged a minute (the rest is skipped and counted)
SAY_EVERY = 60.0      # s: a screen of it that keeps failing (to start or to draw) is said at most this often
MOST_NOTE = 400       # characters of a note under one of its settings (Module.notes) that the dashboard shows
MOST_MEMORY = 300 << 20
MOST_DISK = 100 << 20   # bytes a module may keep in its data folder: over that it's stopped and the folder emptied
                        # (each file has its own limit, jail.LIMITS, but nothing else stopped it filling the SD card)


MOST_WHY = 500       # characters of what a module says went wrong (kept in its error, logged, shown on the dashboard)


def _words(value, default: str) -> str:
    """What a module said went wrong, as text of a sensible length (it can send anything)."""
    return (value if isinstance(value, str) and value else default)[:MOST_WHY]


class Child:
    """One running module: its process, and one request at a time."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.lock = threading.Lock()
        self.proc = None
        self.generation = 0
        self.enforced = False
        self.crashes: list[float] = []
        self.error = ""
        self.retired = False      # replaced or stopped from outside: it never starts again (its screens hand over)
        self.asked = 0            # each request's number; its answer must carry it
        self.used = time.monotonic()   # when a screen or preview last asked it for anything (``IDLE``)
        self.on_panel = False          # it has drawn a screen for the panel, not only previews
        self.kept = False              # it has a background task (bongo/sandbox/background.py): never stopped for being idle
        self.frame_at = None           # when a screen of it last drew a frame for the panel (its page calls give way meanwhile)
        self.frame_every = None        # ...and about how often it does (s), and the screens waiting to draw one just now:
        self.framing: set = set()      # a page call waits for the frame due next (bongo/sandbox/background.py)
        self.log = modlog.logger(spec["id"])     # its lines in the Logs, under its id
        self.output = modlog.Output(spec["id"])  # what it prints and logs (at most modlog.MOST_LINES a minute)
        self.said = modlog.Every(SAY_EVERY)      # a screen's failure, at most once a minute for each look

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _start(self):
        if self.retired:
            raise ChildError("stopped")
        recent = [t for t in self.crashes if time.monotonic() - t < REST]
        if len(recent) >= CRASHES:
            raise ChildError(f"stopped after crashing {CRASHES} times: {self.error}")
        jail.kill_user(self.spec["uid"])          # anything left of an earlier run
        spec = {**self.spec, "stage": str(jail.run_dir() / f"stage-{self.spec['id']}")}
        if self.spec.get("net") == "gate":
            from bongo.sandbox.gate import gate
            g = gate()
            g.allow(self.spec["id"], self.spec.get("sites", []), self.spec["uid"])
            spec["gate"] = str(g.path)
        hardware = sys.modules.get("bongo.hardware.service")   # (only ever loaded while Hardware is on)
        if hardware is not None and (path := hardware.socket_for(self.spec)):
            spec["hardware"] = path               # the hardware broker's socket, for a module given a pin or a device
        elif getattr(hardware, "_running", None) is None:   # (not loaded, or switched off)
            spec["hardware_off"] = True           # (its direct access says "hardware is off": HardwareError)
        try:
            if jail.can_shut_in():
                Path(spec["stage"]).mkdir(mode=0o700, exist_ok=True)
            self.proc = jail.spawn(spec)
            self.reader = _Reader(self.proc.stdout.fileno())
            self.writer = _Writer(self.proc.stdin.fileno(), self.reader)
            self.generation += 1
            threading.Thread(target=self._log, args=(self.proc,), daemon=True, name=f"module-{self.spec['id']}").start()
        except (OSError, RuntimeError) as error:    # (no memory or processes left, no room for a thread, ...)
            self._crashed(f"couldn't start it: {error}")
            raise ChildError(self.error) from None
        _watch(self)
        header, _ = self._exchange(None, START_WAIT)
        if not header.get("ok"):
            why = _words(header.get("error"), "it didn't start")
            self._crashed(why)
            raise ChildError(why)
        self.enforced = bool(header.get("enforced"))
        self.described = header.get("module")
        self.log.info("module %s: its process started", self.spec["id"])

    def _log(self, proc):
        """What the module prints and logs, a line at a time, into the Logs under its id (bongo/sandbox/modlog.py: at
        most modlog.MOST_LINES a minute, each cut short, its secrets blanked out). A ``logging`` record or an uncaught
        exception comes as one line of JSON after host.MARK, with its level and traceback."""
        fd, buf, skipping = proc.stderr.fileno(), b"", False
        if getattr(self, "output", None) is None:
            self.output = modlog.Output(self.spec["id"])
        try:
            while True:
                try:
                    part = os.read(fd, 4096)
                except OSError:
                    return
                if not part:
                    return
                buf += part
                lines = buf.split(b"\n")
                buf = lines.pop()
                if skipping:                          # the rest of a line already cut: dropped up to its end
                    if lines:
                        lines, skipping = lines[1:], False
                    else:
                        buf = b""
                if len(buf) > 8192:                   # a line with no end: its start (secrets hidden before it is cut)
                    lines.append(buf)
                    buf, skipping = b"", True
                for line in lines:
                    self._said_line(line.decode("utf-8", "replace"))
        finally:
            self.output.flush()

    def _said_line(self, line: str) -> None:
        if not line.strip() or not self.output.take():   # (over its allowance: counted, never read any further)
            return
        if line.startswith(MARK):
            import json
            try:
                said = json.loads(line[len(MARK):])
                level, name, words, trace = (modlog.level_of(said.get("lv")), str(said.get("n") or ""),
                                             str(said.get("m", "")), str(said.get("tr") or ""))
            except (ValueError, AttributeError, TypeError, RecursionError):
                self.output.write(logging.INFO, line)
                return
            own = f"bongo_ext_{self.spec.get('module_id', self.spec['id'])}"
            name = "" if name in ("", "root", own) else name.removeprefix(own + ".")
            name = "".join(c for c in name if c.isprintable())[:60]
            self.output.write(level, f"{name}: {words}" if name else words, trace)
        else:
            self.output.write(logging.INFO, line)

    def _exchange(self, msg, wait, most_body=wire.MOST_BODY):
        self.reader.deadline = time.monotonic() + wait
        try:
            if msg is not None:
                self.asked += 1
                msg = {**msg, "n": self.asked}
                wire.send(self.writer, msg)
            header, body = wire.recv(self.reader, most_body)
            if msg is not None and header.get("n") != self.asked:
                raise ValueError("an answer out of turn")
            return header, body
        except (TimeoutError, wire.WireError, OSError, ValueError) as error:
            self._crashed(f"{error}", wait=not isinstance(error, TimeoutError))
            raise ChildError(str(error)) from None

    def _said(self, text) -> str:
        """What the module printed or said went wrong, fit for the log: never with one of its secrets in it."""
        from bongo import private
        return private.hide(self.spec.get("module_id", self.spec["id"]), text)

    def _crashed(self, why: str, wait: bool = True):
        why = self._said(why) + self._ended(wait)
        self.error = why
        self.crashes = [t for t in self.crashes if time.monotonic() - t < REST] + [time.monotonic()]
        self.log.warning("module %s stopped: %s", self.spec["id"], why)
        rested = getattr(self, "rest_said", None)    # (the memory and disk watcher count crashes too: >=, said once a rest)
        if len(self.crashes) >= CRASHES and (rested is None or time.monotonic() - rested >= REST):
            self.rest_said = time.monotonic()
            self.log.warning("module %s: stopped %d times in %d minutes: not started again for %d minutes",
                             self.spec["id"], CRASHES, REST // 60, REST // 60)
        self.stop()

    def _ended(self, wait: bool = True) -> str:
        """How its process ended, if it has ("; its process exited with code 3"), for a crash. Nothing for one still
        running (a hang: it is stopped next, and never waited for)."""
        proc = self.proc
        if proc is None:
            return ""
        try:
            code = proc.wait(0.3) if wait else proc.poll()   # (it closed its end as it went: a moment to be sure)
        except Exception:  # noqa: BLE001 - still running
            return ""
        if code is None:
            return ""
        if code < 0:
            import signal
            try:
                name = signal.Signals(-code).name
            except ValueError:
                name = f"signal {-code}"
            return f"; its process was ended by {name}" + (" (out of memory?)" if name == "SIGKILL" else "")
        return f"; its process exited with code {code}"

    def ended(self, why: str) -> None:
        """Its process is being stopped from outside (switched off, removed, a new version): said once, if it was running."""
        if self.alive():
            self.log.info("module %s: its process stopped (%s)", self.spec["id"], why)

    def call(self, msg: dict, wait: float, body: bool = False, most_body: int = wire.MOST_BODY, lock_wait: float | None = None):
        if not self.lock.acquire(timeout=wait + 1 if lock_wait is None else lock_wait):
            raise Busy("busy")
        self.used = time.monotonic()
        try:
            if not self.alive():
                self._start()
            header, data = self._exchange(msg, wait, most_body)
            if not header.get("ok"):
                raise ChildError(self._said(_words(header.get("error"), "failed")))
            return (header, data) if body else header
        finally:
            self.lock.release()

    def describe(self) -> dict:
        with self.lock:
            self.used = time.monotonic()
            if not self.alive():
                self._start()
            return self.described

    def close(self, handle: int, generation: int):
        if generation != self.generation or not self.alive() or not self.lock.acquire(timeout=0.5):
            return
        try:
            self._exchange({"op": "close", "h": handle}, 1.0)
        except ChildError:
            pass
        finally:
            self.lock.release()

    def stop(self):
        """End it at once (and everything it started): never waits on the module."""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.kill()
        except OSError:
            pass
        _kill_own(self)
        try:
            proc.wait(2.0)
        except Exception:  # noqa: BLE001 - it's been killed; the kernel tidies up
            pass
        for f in (proc.stdin, proc.stdout):
            try:
                f.close()
            except OSError:
                pass


_watched: list[Child] = []
_watch_lock = threading.Lock()


def _watch(c: Child):
    """Every few seconds: a module using too much memory (all its processes together) is stopped, and so is one
    started only for previews that nobody has asked for anything for a while, so it isn't left using the CPU."""
    with _watch_lock:
        _watched[:] = [w for w in _watched if w.alive() and w is not c] + [c]
        if len(_watched) > 1:
            return

    def run():
        while True:
            time.sleep(WATCH_EVERY)
            with _watch_lock:
                now = [w for w in _watched if w.alive()]
                _watched[:] = now
            if not now:
                with _watch_lock:
                    if not _watched:
                        return
                continue
            for w in now:
                idle = PANEL_IDLE if w.on_panel else IDLE
                if not w.kept and time.monotonic() - w.used > idle and w.lock.acquire(blocking=False):
                    try:                             # (never while a screen is asking it something)
                        if time.monotonic() - w.used > idle:
                            w.log.info("module %s: not used for a while, stopped until it's next needed", w.spec["id"])
                            w.stop()
                    finally:
                        w.lock.release()
                    continue
                kept = jail.disk_of(w.spec["data"], MOST_DISK)
                if kept > MOST_DISK:
                    w.error = f"kept too much on the SD card (over {MOST_DISK >> 20} MB, or more than {jail.MOST_ENTRIES} files): its data folder was emptied"
                    w.log.warning("module %s stopped: %s", w.spec["id"], w.error)
                    w.crashes.append(time.monotonic())
                    with w.lock:
                        w.stop()
                    jail.empty(w.spec["data"])
                    continue
                used = jail.memory_of(w.spec["uid"])
                if used > MOST_MEMORY:
                    w.error = f"used too much memory ({used >> 20} MB)"
                    w.log.warning("module %s stopped: %s", w.spec["id"], w.error)
                    w.crashes.append(time.monotonic())
                    proc = w.proc
                    if proc is not None:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    _kill_own(w)
    threading.Thread(target=run, daemon=True, name="module-memory").start()


CHILDREN: dict[str, Child] = {}
_children_lock = threading.Lock()


def _kill_own(c: Child) -> None:
    """End what runs as ``c``'s user, unless a newer child of the same module has taken that user over (an old
    child that is being stopped late must not kill it: its own process has been killed already)."""
    newer = CHILDREN.get(c.spec["id"])
    if newer is not None and newer is not c and newer.spec.get("uid") == c.spec["uid"]:
        return
    jail.kill_user(c.spec["uid"])


def child(spec: dict) -> Child:
    with _children_lock:
        c = CHILDREN.get(spec["id"])
        if c is None or c.spec != spec:
            if c is not None:
                c.retired = True
                with c.lock:
                    c.ended("a new version, or what it may use, changed")
                    c.stop()
            c = CHILDREN[spec["id"]] = Child(spec)
        return c


def stop(module_id: str, why: str = "switched off, removed, updated or the Matrix stopping"):
    with _children_lock:
        c = CHILDREN.pop(module_id, None)
    if c:
        c.retired = True
        with c.lock:
            c.ended(why)
            c.stop()


def renew(module_id: str) -> None:
    """End its process now, if it is running, so the next screen or tick starts it afresh with what it is given then
    (the hardware broker's socket, switched on or off: bongo/hardware/service.py). Not a crash: its background task's
    ``stop`` is called first, and its screens start again in the new process."""
    c = CHILDREN.get(module_id)
    if c is None:
        return
    from bongo.sandbox import background
    background.goodbye(module_id)             # (nothing if it isn't running: it never starts a process)
    with c.lock:                              # (under its lock: one being started just now, with what was given before
        if c.alive():                         # the switch, is waited for and ended too, never left as it was)
            c.ended("started again for the hardware switch")
            c.stop()


def stop_all():
    for module_id in list(CHILDREN):
        stop(module_id)


class RemoteStyle(Style):
    """A style of an imported module: each frame comes from its child."""
    spec: dict = {}
    style_name: str = ""

    def setup(self):
        self.child = child(self.spec)
        self.blank = self.ctx.canvas()
        self.info = {"width": self.ctx.width, "height": self.ctx.height, "tz": getattr(self.ctx.tz, "key", None),
                     # not the Matrix's location (Settings): the import screen says a module can't see your settings,
                     # and where you live is one of them. A module that needs a place asks for it in its own settings
                     "seed": self.ctx.rng.getrandbits(32), "home": None, "calendar": self.ctx.calendar,
                     "preview": self.ctx.preview,
                     "popup": getattr(self.ctx, "popup", None)}   # a pop-up's data (bongo/popups.py): None for a screen
        if self.spec.get("readings"):
            self.info["readings"] = self._readings()
        own = self.spec.get("settings")           # the module's own settings (its card in Settings), read-only
        if own is True:
            from bongo.abilities import STORE
            self.info["module_settings"] = STORE.values(self.spec["id"])   # (its saved secrets among them)
        elif isinstance(own, dict):               # (on the import's test screen: their defaults, never what was typed)
            self.info["module_settings"] = own
        self._create()

    failed = False      # it didn't start, or stopped answering (a pop-up then shows its words: bongo/popups.py)

    def _create(self):
        self.handle = None
        if not self.ctx.preview:
            self.child.on_panel = True
        try:
            header = self.child.call({"op": "create", "style": self.style_name, "settings": self.settings, "ctx": self.info}, CREATE_WAIT, lock_wait=CREATE_LOCK_WAIT)
            handle = header.get("h")
            if type(handle) is not int or not 0 <= handle < 1 << 31:
                raise ChildError("it gave no usable screen number")
            self.handle, self.generation, self.failed = handle, self.child.generation, False
            self.private = self.private or header.get("private") is True   # (said by its setup: Style.private)
            weakref.finalize(self, self.child.close, self.handle, self.generation)
        except ChildError as error:
            if WITHHELD in str(error):
                self.private = True     # (its process withheld why: a private look, or a pop-up's)
            self._say_failed("couldn't start: %s", error)
            self.finished = self.failed = True

    def _say_failed(self, words: str, error) -> None:
        """A screen of it that failed, in the Logs at most once a minute for each look (a broken one in a playlist
        would otherwise say it every time round)."""
        said = getattr(self.child, "said", None)
        due, quiet = said.due(self.style_name) if said is not None else (True, 0)
        if due:
            modlog.logger(self.spec["id"]).warning("module %s, %s: " + words + "%s", self.spec["id"], self.style_name, self._why(error),
                                   modlog.again(quiet))

    def _why(self, error) -> str:
        """What went wrong, fit for the log: for a private look (Style.private) only that it did."""
        if self.private or getattr(self.ctx, "popup", None) is not None:   # (a pop-up's: its data may be in it)
            return "details withheld (a private look)"
        return self.child._said(error)

    most_overrun = 60.0   # s an imported screen may stay past its time while busy (a built-in one: player.OVERRUN)

    def _readings(self) -> dict:
        """The known kinds this module asked for ("readings" in its spec), as it may read them now: the samples in a
        preview, what the hardware helper last read on the panel (none while Hardware is off)."""
        kinds = self.spec.get("readings") or ()
        if self.ctx.preview:
            from bongo.module import sample_readings
            return sample_readings(kinds)
        hardware = sys.modules.get("bongo.hardware.service")   # (only ever loaded while Hardware is on)
        return hardware.readings_for(self.spec["id"], kinds) if hardware is not None else {}

    def press(self, name):
        """A short press of one of its real buttons while this screen is on the panel (never a preview's)."""
        if self.handle is None or self.generation != self.child.generation or self.ctx.preview:
            return
        try:
            self.child.call({"op": "press", "h": self.handle, "name": name}, FRAME_WAIT, lock_wait=FRAME_LOCK_WAIT)
        except ChildError as error:
            modlog.logger(self.spec["id"]).warning("module %s, %s: the %s button: %s", self.spec["id"], self.style_name, name, self._why(error))

    def act(self, name):
        if self.handle is None or self.generation != self.child.generation:
            return
        try:
            self.child.call({"op": "act", "h": self.handle, "name": name}, FRAME_WAIT)
        except ChildError as error:
            modlog.logger(self.spec["id"]).warning("module %s, %s: the %s button: %s", self.spec["id"], self.style_name, name, self._why(error))

    def render(self, now):
        if self.handle is not None and (self.generation != self.child.generation or not self.child.alive()):
            self._create()          # its child was restarted (switched back on, a setting changed): start again there
        if self.handle is None:
            self.finished, self.stay = True, False
            return self.blank
        if not self.ctx.preview:
            self.child.framing.add(id(self))       # (a frame for the panel is waiting: page calls give way)
        try:
            msg = {"op": "render", "h": self.handle, "now": now.isoformat(), "hand_over_at": self.hand_over_at}
            if self.spec.get("readings"):            # (as the panel's status goes with a tick: hardware-scoping.md, 4)
                msg["readings"] = self._readings()
            header, data = self.child.call(msg, FRAME_WAIT, body=True,
                                           most_body=self.ctx.width * self.ctx.height * 3, lock_wait=FRAME_LOCK_WAIT)
            if data is None or len(data) != self.ctx.width * self.ctx.height * 3:
                raise ChildError("a frame of the wrong size")
            self.finished, self.busy = bool(header.get("finished")), bool(header.get("busy"))
            self.private = bool(header.get("private"))   # (said with every frame: Style.private, bongo/popups.py)
            # (live: said afresh with every frame; only for a module allowed to, its spec's "stay": with abilities,
            # one whose bongo-module.json asks for it and whose owner was told so at import)
            self.stay, self.answered = bool(header.get("stay")) and self.spec.get("stay", True) is not False, time.monotonic()
            self.last = Image.frombytes("RGB", (self.ctx.width, self.ctx.height), data)
            if not self.ctx.preview:
                at, last = time.monotonic(), self.child.frame_at
                if last is not None and at - last < 1.0:
                    every = self.child.frame_every
                    self.child.frame_every = at - last if every is None else every * 0.8 + (at - last) * 0.2
                self.child.frame_at = at
            return self.last
        except Busy:
            # another screen of this module has its child (a preview being set up): this one is fine, it shows
            # its last frame again and asks next frame, rather than going black and ending
            if self.stay and time.monotonic() - getattr(self, "answered", 0.0) > STAY_QUIET:
                self.stay = False   # ...but it isn't kept on the panel for something it can no longer show
            return getattr(self, "last", self.blank)
        except ChildError as error:
            if WITHHELD in str(error):
                self.private = True     # (its own process says it is private: kept so, whatever comes next)
            self._say_failed("%s", error)
            self.handle = None
            self.finished, self.stay, self.failed = True, False, True   # stopped answering: it loses the panel at once
            return self.blank
        finally:
            self.child.framing.discard(id(self))


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def build(described: dict, spec: dict) -> Module:
    """A Module from a module's description (made at install) whose styles run in its child."""
    styles = {}
    for name, s in described["styles"].items():
        styles[name] = type(f"Remote_{described['id']}_{name}", (RemoteStyle,), {
            "spec": spec, "style_name": name, "defaults": s.get("defaults") or {}, "choices": s.get("choices") or {},
            "limits": {k: tuple(v) for k, v in (s.get("limits") or {}).items()}, "swatches": s.get("swatches") or {},
            "basic": tuple(s.get("basic") or ()), "group": s.get("group"), "fps": int(s.get("fps") or 10),
            "secrets": tuple(s.get("secrets") or ()),
            "popup_only": s.get("popup_only") is True, "private": s.get("private") is True})   # (bongo/popups.py)
    return Module(id=described["id"], name=described["name"], styles=styles, defaults=described.get("defaults") or {},
                  notes={str(k): str(v)[:MOST_NOTE] for k, v in _dict(described.get("notes")).items()},
                  description=described.get("description") or "", choices=described.get("choices") or {},
                  limits={k: tuple(v) for k, v in (described.get("limits") or {}).items()},
                  basic=tuple(described.get("basic") or ()), item_fields=described.get("item_fields") or {},
                  suggestions=described.get("suggestions") or {}, choice_names=described.get("choice_names") or {},
                  help=described.get("help") or None, actions=described.get("actions") or {},
                  secrets=tuple(str(n) for n in described.get("secrets") or ()))
