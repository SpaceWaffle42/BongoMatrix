"""The Matrix's side of an imported module's background task (``bongo.module.Background``): for each module
that asked for one, whose owner agreed, and that is switched on, a thread here asks the module's child process
for a ``tick`` every few seconds.

It has nothing to do with the player: no frame ever waits for a tick. The tick runs in the module's own process
(the same one that draws its screens, shut in as before), under the same limits. One that takes longer than
``TICK_WAIT`` is a hang: the process is stopped (``remote.Child``) and started again after a rest that grows
(``BACKOFF``), and it is said in the log once, not every time. Switched off or removed, the thread ends and the
process is stopped: off still means not loaded or run at all.

What comes back from a tick is small and checked here: a status line (bongo/abilities.py) and what it asks of
the panel (bongo/controls.py). What goes with a tick, for a module that asked for hardware (module API 4): the known
kinds it may read ("readings", as the panel's status goes) and its buttons' presses since the last tick ("presses").

Every tick also carries the module area's size and the safe area, and, for a module that asked ("address"), the
Matrix's web address (module API 3: ``Panel.size``, ``Panel.safe_area``, ``Panel.address``). For a module with a page
on the dashboard ("page", bongo/pages.py) the thread also hands its task what its pages did as soon as it happens
(an "op": "page" call between ticks, under the same limits as a tick), and passes on what the task sent them. A
process started afresh is told of every page open now, so a crash or an update loses no page.
"""
from __future__ import annotations

import collections
import datetime as dt
import logging
import sys
import threading
import time
from zoneinfo import ZoneInfo

from bongo import pages
from bongo.sandbox import modlog, remote

log = logging.getLogger("bongo.modules")   # (each module's own lines: modlog.logger, under its id)

TICK_WAIT = 5.0                       # s for one tick (the first one starts the task too)
BACKOFF = (5, 30, 300, 300, 1800)     # s before trying again after 1, 2, 3... failures in a row
FIRST = 0.2                           # s before a task's first tick
STOP_WAIT = 2.0                       # s a task's ``stop`` may take (switched off, removed, the Matrix stopping)

RUNNERS: dict[str, "Runner"] = {}
CONTROLS = None                       # bongo.controls.Controls, once the display has one (``attach``)
CONFIG = None                         # config(): the saved config, read when needed (``attach``)
AREA_FOR = 2.0                        # s the module area and the address are kept before the config is read again
PAGE_GAP = 0.05                       # s at least between two calls for its pages (they come in batches meanwhile)
PAGE_GAP_ON_PANEL = 0.3               # ...while one of its screens is on the panel, its frames come first: page calls
#                                       are this far apart at least (and 3 times as long as the last one took), each
#                                       waits for the frame due next to be drawn rather than hold the process meanwhile,
#                                       and each hands over only as many events as its hooks get through in half a frame
#                                       (one at least). The rest wait; a browser with more than pages.MOST_INBOX_BROWSER
#                                       of its messages waiting has any more dropped as too fast
PAGE_BUDGET = 1.0                     # s of its hooks' time one page call is given at most (by how many events it is
#                                       handed: one at least), so a slow hook never runs a call into TICK_WAIT; the
#                                       rest wait their turn (each browser's up to pages.MOST_INBOX_BROWSER)
ON_PANEL = 1.0                        # s since its last frame on the panel that a screen of it counts as on
_lock = threading.Lock()
_area: dict = {"at": -1e9, "value": None}


def area(address: bool) -> dict:
    """What every tick tells a background task of the panel: the module area's size (what its screens draw at), the
    safe area, and, if it asked for it ("abilities": {"address": true}), the Matrix's web address (like kitchen.local)."""
    now = time.monotonic()
    if now - _area["at"] > AREA_FOR or _area["value"] is None:
        value = {}
        try:
            config = CONFIG() if CONFIG is not None else None
        except Exception:   # noqa: BLE001 - a config that can't be read just now: the last one known
            config = None
        if config:
            from bongo import netname
            from bongo.safe_area import SafeArea
            try:
                safe = SafeArea.from_config(config)
                value["size"] = [safe.width, safe.height]
                value["safe_area"] = {"top": safe.top, "right": safe.right, "bottom": safe.bottom, "left": safe.left,
                                      "panel_width": safe.panel_width, "panel_height": safe.panel_height}
            except (KeyError, TypeError, ValueError):
                pass
            value["address"] = f"{netname.host_name(config.get('name'), netname.mac_suffix())}.local"
        if value or _area["value"] is None:
            _area["value"] = value
        _area["at"] = now
    out = dict(_area["value"] or {})
    if not address:
        out.pop("address", None)
    return out


class _Gone(threading.Event):
    """A runner's "stop" flag: setting it also wakes the runner, whatever it is waiting for."""

    def __init__(self, wake: threading.Event):
        super().__init__()
        self.wake = wake

    def set(self):
        super().set()
        self.wake.set()


_details: dict = {"at": None, "by_id": {}}


def details(module_id: str):
    """(how its process is started, the controls it was given, all it was allowed) for a module with a background task, as
    installed now; None if it has none. Read again only when the list of installed modules has changed, so a
    change there (another version, its sites switch) is what the very next tick goes by."""
    from bongo import addons

    path = addons.state_file()
    try:
        st = path.stat()
        at = (str(path), st.st_mtime_ns, st.st_ino, st.st_size)   # (each save is a new file put in its place)
    except OSError:
        at = (str(path), None)
    with _lock:
        if _details["at"] != at:
            _details["by_id"] = {
                k: (addons.spec_for(k, info), tuple(info["abilities"].get("controls", ())), info["abilities"])
                for k, info in addons.installed().items()
                if (info.get("abilities") or {}).get("background") and (info.get("described") or {}).get("background")}
            _details["at"] = at
        return _details["by_id"].get(module_id)


class Runner(threading.Thread):
    """One module's background task, as seen from the Matrix."""

    def __init__(self, module_id: str, zone: str | None):
        super().__init__(daemon=True, name=f"background-{module_id}")
        self.module_id, self.zone = module_id, zone
        self.nudged = threading.Event()   # something for it now: one of its pages did something (``nudge``)
        self.gone = _Gone(self.nudged)
        self.fails = 0
        self.refused: list = []
        self.child = None             # the module's process, as last asked
        self.heard = None             # (that process, its generation) when its task was last told of its pages
        self.presses = collections.deque(maxlen=16)   # its buttons' presses while none of its screens was on the panel
        self.page_took = 0.0          # s its last page call took (``_give_way``)
        self.page_each = 0.0          # ...and about how long its hooks take for each event
        self.log = modlog.logger(module_id)
        self.started = None           # (its process, generation) whose task was last said to have started

    def nudge(self) -> None:
        """One of its pages has done something: it is handed over now, not at the next tick."""
        self.nudged.set()

    def press(self, name: str) -> None:
        """A press for its background task, given at the next tick (``bongo.hardware.service.deliver``)."""
        self.presses.append(name)

    def run(self):
        from bongo.abilities import STORE

        due = time.monotonic() + FIRST
        while not self.gone.is_set():
            left = due - time.monotonic()
            # (its pages' news goes at once, but only to a task that is running: not while it is resting after a fault)
            pending = not self.fails and pages.HUB.waiting(self.module_id)
            if left > 0 and not pending:
                self.nudged.wait(left)
                self.nudged.clear()
                continue
            ticking = left <= 0
            try:
                if not ticking:
                    self._give_way()
                    started = time.monotonic()
                wait = self.tick() if ticking else self.page_call()
                if ticking:
                    due = time.monotonic() + wait
                else:
                    self.page_took = time.monotonic() - started
                    gap = max(PAGE_GAP_ON_PANEL, 3 * self.page_took) if self._on_panel() else PAGE_GAP
                    self.gone.wait(gap)
                if self.fails and not self.gone.is_set():
                    self.log.info("module %s: its background task is running again", self.module_id)
                    self.fails = 0
            except remote.Busy:               # one of its screens has its process just now: next time
                if ticking:
                    due = time.monotonic() + 1.0
                else:
                    self.gone.wait(0.05)
            except Exception as error:  # noqa: BLE001 - whatever a module does, this thread carries on
                if self.gone.is_set():
                    return
                self.fails += 1
                wait = BACKOFF[min(self.fails, len(BACKOFF)) - 1]
                due = time.monotonic() + wait
                why = str(error) if isinstance(error, remote.ChildError) else f"{type(error).__name__}: {error}"
                if self.fails == 1:           # said once; "running again" when it is
                    # (a process that hung or died has been said, as a warning, where it was stopped: remote.Child)
                    ended = isinstance(error, remote.ChildError) and self.child is not None and not self.child.alive()
                    self.log.log(logging.INFO if ended else logging.WARNING,
                            "module %s: its background task stopped (%s); it will be tried again, less and less often",
                            self.module_id, why[:300], exc_info=None if isinstance(error, remote.ChildError) else error)
                STORE.say(self.module_id, f"Not running: {why}", ok=False, by="matrix")

    def tick(self) -> float:
        header = self._call("tick")
        if header is None:
            return 0.0
        try:
            return max(1.0, min(3600.0, float(header.get("every", 5))))
        except (TypeError, ValueError):
            return 5.0

    def _on_panel(self) -> bool:
        shown = getattr(self.child, "frame_at", None)
        return isinstance(shown, float) and time.monotonic() - shown < ON_PANEL

    def _give_way(self) -> None:
        """While a screen of it is on the panel, a page call that would still be running when its next frame is due
        (or while a frame is waiting) waits for that frame to be drawn first: the screen keeps its frame rate."""
        child = self.child
        if child is None or not self._on_panel():
            return
        shown, every = child.frame_at, child.frame_every or 0.1
        if not child.framing and time.monotonic() + self.page_took < shown + every:
            return                            # (done before the next frame is due)
        end = time.monotonic() + min(ON_PANEL, 2 * every + 0.05)
        while (child.framing or child.frame_at == shown) and time.monotonic() < end and not self.gone.is_set():
            time.sleep(0.002)

    def _page_allowed(self) -> bool:
        """Whether its page may be used at all (pages.refused: never with secrets, home network or hardware)."""
        from bongo import addons
        return pages.refused(addons.installed().get(self.module_id)) is None

    def page_call(self) -> None:
        """What its pages did since the last call, handed to its task now ("op": "page")."""
        self._call("page")

    def _call(self, op: str) -> dict | None:
        from bongo.abilities import STORE

        known = details(self.module_id)
        with _lock:                           # (so it can't start a process for a module just switched off)
            if RUNNERS.get(self.module_id) is not self or known is None:
                self.gone.set()
                return None
            spec, allowed, asked = known
            child = remote.child(spec)
            child.kept = True                 # (its ticks may be an hour apart: that isn't being idle)
            self.child = child
        msg = {"op": op, "settings": STORE.values(self.module_id, asked), "area": area(bool(asked.get("address")))}
        if op == "tick":
            now = dt.datetime.now(ZoneInfo(self.zone)) if self.zone else dt.datetime.now().astimezone()
            msg.update(now=now.isoformat(), refused=self.refused[:16])
            kinds = (asked.get("hardware") or {}).get("readings")
            hardware = sys.modules.get("bongo.hardware.service")   # (only ever loaded while Hardware is on)
            if kinds:
                msg["readings"] = hardware.readings_for(self.module_id, kinds) if hardware is not None else {}
        if "status" in allowed and CONTROLS is not None:
            msg["panel"] = CONTROLS.status()
        events = []
        paged = bool(asked.get("page")) and self._page_allowed()
        if paged:
            process = (child, child.generation if child.alive() else None)
            most = pages.MOST_EVENTS
            if op == "page" and self.page_each > 0:   # (as many as its hooks get through in PAGE_BUDGET, or half a
                budget = 0.5 * (child.frame_every or 0.1) if self._on_panel() else PAGE_BUDGET   # frame on the panel)
                most = max(1, min(most, int(budget / self.page_each)))
            events = pages.HUB.take(self.module_id, most)
            if process != self.heard:         # a process started afresh (or not yet started): told of every page open now
                open_now = pages.HUB.open_pages(self.module_id)
                devices = {s["device"] for s in open_now}
                events = [{"kind": "opened", "sender": s} for s in open_now] + [
                    e for e in events if e.get("kind") == "message" and e["sender"]["device"] in devices]
            if events or op == "tick":
                msg["pages"] = events
        else:
            pages.HUB.drop(self.module_id)   # (no page, or a refused one: nothing of the kind is handed on)
        if op == "page" and not events:
            return None
        presses = []
        if op == "tick":                  # (only a tick carries presses; taken just before the call, so a fault above loses none)
            presses = [self.presses.popleft() for _ in range(len(self.presses))]
            if presses:
                msg["presses"] = presses
        try:
            started = time.monotonic()
            header = child.call(msg, TICK_WAIT, most_body=0)   # (an answer is a few words, never a frame)
            if op == "page" and events:
                took = (time.monotonic() - started) / len(events)
                self.page_each = took if not self.page_each else 0.7 * self.page_each + 0.3 * took
        except (remote.ChildError, remote.Busy) as error:   # (busy, or it failed: the presses wait for the next tick, in order)
            if presses:
                self.presses.extendleft(reversed(presses))
            if events and isinstance(error, remote.Busy):
                pages.HUB.put_back(self.module_id, events)
            raise
        if paged:
            self.heard = (child, child.generation)
        if op == "tick":
            self.refused = []
            process = (child, getattr(child, "generation", None))
            if process != self.started:       # its first tick in this process: the task has started (said once; after
                if not self.fails:            # a fault, "running again" says it instead)
                    self.log.info("module %s: its background task started", self.module_id)
                self.started = process
        if self.gone.is_set():
            return None
        said = header.get("status")
        if isinstance(said, dict):
            STORE.say(self.module_id, said.get("text", ""), ok=said.get("ok") is not False)
        elif (STORE.status(self.module_id) or {}).get("by") == "matrix":
            STORE.say(self.module_id, "")     # it's running again and has nothing to say: "Not running" goes
        commands = header.get("commands") or []
        if CONTROLS is not None and commands:
            self.refused = (self.refused + CONTROLS.apply(self.module_id, allowed, commands))[-16:]
        if paged and header.get("page"):
            pages.HUB.deliver(self.module_id, header["page"])   # (its own pages only: the id is the Matrix's)
        return header


def attach(live, modules: dict, config) -> None:
    """Give background tasks the panel's controls (``config()``: the saved config, read when one is needed)."""
    global CONTROLS, CONFIG
    from bongo.controls import Controls
    CONTROLS = Controls(live, modules, config)
    CONFIG = config
    _area["at"] = -1e9
    pages.HUB.nudge = nudge


def nudge(module_id: str) -> None:
    """One of a module's pages did something: its runner hands it over now (bongo/pages.py)."""
    runner = RUNNERS.get(module_id)
    if runner is not None:
        runner.nudge()


def sync(config: dict | None = None) -> None:
    """Make the running background tasks match what is installed and switched on: start the ones that should
    be running and stop (process and all) the ones that shouldn't."""
    from bongo import addons, config as cfg
    from bongo.abilities import STORE

    off = cfg.modules_off(config or {})
    zone = (config or {}).get("timezone") or None
    wanted = {k for k, info in addons.installed().items()
              if (info.get("abilities") or {}).get("background") and (info.get("described") or {}).get("background") and k not in off}
    stopped = []
    with _lock:
        for module_id in list(RUNNERS):
            if module_id not in wanted:
                RUNNERS.pop(module_id).gone.set()
                stopped.append(module_id)
        for module_id in wanted:
            runner = RUNNERS.get(module_id)
            if runner is None or not runner.is_alive():
                runner = RUNNERS[module_id] = Runner(module_id, zone)
                runner.start()
            else:
                runner.zone = zone
    for module_id in stopped:
        pages.HUB.shut(module_id)             # its pages on the dashboard are told it is off
        goodbye(module_id)
        remote.stop(module_id)
        STORE.say(module_id, "")


def goodbye(module_id: str) -> None:
    """Its task's ``stop`` (a last word to whatever it is connected to), if its process is running: at most
    ``STOP_WAIT`` seconds. One that takes longer is cut off (its process is stopped). Never starts a process."""
    c = remote.CHILDREN.get(module_id)
    if c is None or not c.lock.acquire(timeout=STOP_WAIT):   # (a tick under way may finish first)
        return
    try:
        if c.alive():
            c._exchange({"op": "stop"}, STOP_WAIT)
    except remote.ChildError:
        pass                                 # (hung or crashed: _exchange has stopped it, and said so once)
    finally:
        c.lock.release()


def drop(module_id: str) -> None:
    """Its background task is no longer asked for anything (while another version of it is put in place, or it
    is removed); ``sync`` starts it again if it should run. Its ``stop`` is called first."""
    with _lock:
        runner = RUNNERS.pop(module_id, None)
    if runner is not None:
        runner.gone.set()
        goodbye(module_id)


def stop_all() -> None:
    """The Matrix is stopping: every task's ``stop`` at once (all together within ``STOP_WAIT``), then every process."""
    with _lock:
        gone = list(RUNNERS.values())
        RUNNERS.clear()
    for runner in gone:
        runner.gone.set()
    said = [threading.Thread(target=goodbye, args=(r.module_id,), daemon=True) for r in gone]
    for t in said:
        t.start()
    for t in said:
        t.join(STOP_WAIT + 1.5)
    for runner in gone:
        remote.stop(runner.module_id)
