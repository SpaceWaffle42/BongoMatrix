"""Power and heat: is the power supply too weak, or the Pi running hot? (failure-modes council, 30 Nov 2026: A)

A weak power supply is the commonest cause of a Matrix that flickers, freezes or restarts by itself, and nothing on
the panel says so. The Pi's firmware knows: its throttle flags (``get_throttled``) say when the voltage has dropped
too low and when it is slowing the processor down for heat. Once a minute this reads them, and the processor's
temperature, and:

- logs a warning when a problem starts (kept on the card by bongo/events.py, so it is in Logs and Download logs)
  and a line when it is over;
- gives the dashboard what to say on Now, Settings > Device and Logs (``status``, in ``/api/state``; the words are
  in bongo/notices.py);
- puts a 10 s line on the panel once a problem has lasted ``LASTING`` (5 minutes), then once an hour while it lasts
  (``PanelLines``: never in the sleep hours, and only with Settings > Device "Show warnings on the panel" on).

Running hot is the firmware slowing the processor down (and not for the voltage), or 80 °C. The firmware's softer
"holding back for heat" flag trips at 60 °C on some boards, so it is only noted in the log (council W1, Q7).

The flags are read from the firmware's own file in /sys (no process started), or from ``vcgencmd get_throttled``.
Where there is neither (a PC, Docker, CI: not a Pi) the monitor stops at its first look: no warnings, no errors,
nothing logged. A Pi whose read fails (vcgencmd timing out under start-up load) is asked again a minute later. The
temperature alone is never used, as a PC's sensors would mean something else.

It also caps the system journal (``cap_journal``): a display that keeps failing to start logs every attempt, and
the journal should never fill the card. That is a small rule for journald, written the way bongo/net.py writes
NetworkManager's, only on a Pi and only as root.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

from bongo import durable
from bongo.notices import LOG, PANEL

log = logging.getLogger("bongo.health")

THROTTLED = Path("/sys/devices/platform/soc/soc:firmware/get_throttled")   # the firmware's flags (Raspberry Pi kernels)
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")                     # the processor, in thousandths of a degree
JOURNAL_RULE = Path("/etc/systemd/journald.conf.d/bongo-matrix.conf")

EVERY = 60          # seconds between looks (council: once a minute)
HOT = 80.0          # degrees C: running hot from here, whatever the flags say
LINGER = 600        # seconds a warning stays on the dashboard after it was last seen, so it doesn't flicker on and off
LASTING = 300       # seconds without a break after which a problem counts as lasting: the panel says it (council W1, Q6)
AGAIN = 3600        # seconds before the panel says the same problem again

UNDER_NOW = 1 << 0        # under-voltage now
THROTTLED_NOW = 1 << 2    # slowed down now (for voltage or heat)
SOFT_TEMP_NOW = 1 << 3    # soft temperature limit now (the firmware is holding the processor back a little for heat)
UNDER_SINCE = 1 << 16     # under-voltage has happened since the Pi started

_now = time.monotonic     # (the clock everything here counts with)
_run = subprocess.run
_which = shutil.which


def read_throttled() -> int | None:
    """The firmware's throttle flags, or None where there is no Pi firmware to ask. OSError: there is, but it didn't
    answer this time."""
    try:
        return int(THROTTLED.read_text().strip(), 16)
    except (OSError, ValueError):
        pass
    if not _which("vcgencmd"):
        if THROTTLED.exists():
            raise OSError(f"{THROTTLED} can't be read")
        return None
    try:
        out = _run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5, check=True).stdout
        return int(out.strip().partition("=")[2], 16)   # "throttled=0x50005"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise OSError(f"vcgencmd get_throttled: {error}") from None


def read_temperature() -> float | None:
    """The processor's temperature in degrees C, or None."""
    try:
        return int(THERMAL.read_text().strip()) / 1000
    except (OSError, ValueError):
        return None


class _Problem:
    """One kind of problem over time: whether it is on, when it was last seen, and its unbroken run of looks."""

    def __init__(self):
        self.active, self.last, self.streak = False, None, None


class Monitor:
    """Looks at the flags and the temperature (``look``, once a minute from ``run``) and says what it found (``status``)."""

    def __init__(self):
        self.problems = {"power": _Problem(), "hot": _Problem()}
        self.soft = False          # the firmware's soft limit for heat (the log only)
        self.available: bool | None = None   # None: not looked yet; False: not a Pi (nothing more is done)
        self.celsius: float | None = None
        self.earlier = False       # under-voltage has happened since the Pi started (the firmware's since-boot flag)
        self._previous: int | None = None
        self._lock = threading.Lock()

    def look(self) -> bool:
        """One look. False once it is clear this isn't a Pi (then nothing else is ever done)."""
        if self.available is False:
            return False
        try:
            flags = read_throttled()
        except Exception:  # noqa: BLE001 - a Pi whose read failed this once: try again next minute
            return True
        if flags is None:
            if self.available is None:
                self.available = False   # not a Pi: inert from here, without a word
                return False
            return True
        try:
            celsius = read_temperature()
        except Exception:  # noqa: BLE001
            celsius = None
        with self._lock:
            first = self.available is None
            self.available, self.celsius = True, celsius
            if flags & UNDER_SINCE and not self.earlier:
                self.earlier = True      # (Logs keeps a note while the warning itself is over)
                if first and not flags & UNDER_NOW:   # before we were looking (an earlier run, or starting up)
                    log.warning("%s", LOG["earlier"])
            new_dip = not first and flags & UNDER_SINCE and not (self._previous or 0) & UNDER_SINCE
            self._previous = flags
            under = bool(flags & UNDER_NOW)
            self._see("power", under or bool(new_dip))
            self._see("hot", bool(flags & THROTTLED_NOW and not under) or (celsius is not None and celsius >= HOT))
            soft = bool(flags & SOFT_TEMP_NOW)
            if soft != self.soft:
                self.soft = soft
                if soft:
                    log.info("%s", LOG["soft"].format(celsius="?" if celsius is None else f"{celsius:.0f}"))
                else:
                    log.info("%s", LOG["soft_ok"])
        return True

    def _see(self, kind: str, seen: bool) -> None:
        now, problem = _now(), self.problems[kind]
        if seen:
            if problem.streak is None:
                problem.streak = now
            problem.last = now
            if not problem.active:
                problem.active = True
                log.warning("%s", self._words(kind))
            return
        problem.streak = None
        if problem.active and now - problem.last >= LINGER:
            problem.active = False
            log.info("%s", LOG["hot_ok"] if kind == "hot" else LOG["power_ok_since"] if self.earlier else LOG["power_ok"])

    def _words(self, kind: str) -> str:
        if kind == "power":
            return LOG["power"]
        return LOG["hot"].format(celsius=self.celsius) if self.celsius is not None else LOG["hot_plain"]

    def lasting(self, kind: str) -> bool:
        """Whether ``kind`` has been seen at every look for ``LASTING`` seconds (then the panel says it)."""
        problem = self.problems[kind]
        return problem.streak is not None and _now() - problem.streak >= LASTING

    def status(self) -> dict | None:
        """What the dashboard's notes need (bongo/notices.py ``dashboard``; None: not a Pi, or not looked yet):
        {"power": bool, "hot": bool, "celsius", "earlier"}."""
        if not self.available:
            return None
        with self._lock:
            return {"power": self.problems["power"].active, "hot": self.problems["hot"].active, "earlier": self.earlier,
                    "celsius": None if self.celsius is None else round(self.celsius, 1)}

    def run(self, stop: threading.Event) -> None:
        """Look once a minute until ``stop``; returns at once where this isn't a Pi."""
        while not stop.is_set():
            if not self.look():
                return
            stop.wait(EVERY)


_monitor: list[Monitor] = []


def start() -> Monitor:
    """The display is starting: look once a minute on a thread of its own. The dashboard asks ``status``."""
    monitor = Monitor()
    _monitor[:] = [monitor]
    threading.Thread(target=monitor.run, args=(threading.Event(),), daemon=True, name="health").start()
    return monitor


def status() -> dict | None:
    """What the dashboard says about power and heat (None: nothing, or not a Pi)."""
    try:
        return _monitor[0].status() if _monitor else None
    except Exception:  # noqa: BLE001 - never a reason for the dashboard to fail
        log.debug("%s", LOG["status_failed"], exc_info=True)
        return None


class PanelLines:
    """The panel's line for a lasting problem (``Monitor.lasting``): "Power too weak" or "Running hot" for 10 s, then
    again once an hour while it lasts. Never in the sleep hours (``asleep()``), and only while ``enabled()`` (Settings >
    Device, "Show warnings on the panel"). ``tick`` once a minute (``run``)."""

    def __init__(self, monitor: Monitor, push, enabled, asleep):
        self.monitor, self.push, self.enabled, self.asleep = monitor, push, enabled, asleep
        self.shown: dict[str, float] = {}

    def tick(self) -> None:
        """Say what is due now (power first: it can be the cause of the rest)."""
        if not self.monitor.available:
            return
        for kind in ("power", "hot"):
            if not self.monitor.lasting(kind):
                continue
            now = _now()
            if kind in self.shown and now - self.shown[kind] < AGAIN:
                continue
            try:
                if not self.enabled() or self.asleep():
                    continue
            except Exception:  # noqa: BLE001 - a config that can't say: nothing on the panel, the dashboard still says it
                continue
            self.shown[kind] = now
            self.push(line(PANEL[kind]))

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(EVERY):
            if self.monitor.available is False:
                return
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - never stops the display
                log.debug("%s", LOG["line_failed"], exc_info=True)


LINE = {"font": "6x13", "two_lines": True}   # regular weight, a clear column between letters; two lines before a smaller font


def line(text: str, seconds: int = 10):
    """A status line as a screen: the Text module's still style (it scrolls a line that doesn't fit, never clips it).
    The panel's other status line, "Back after a power cut", is made here too (bongo/__main__.py)."""
    from bongo.player import Entry
    return Entry(module="text", style="static", seconds=seconds, settings={"text": text, **LINE})


# -- the system journal ------------------------------------------------------------------------------------------------

JOURNAL = ("# Bongo Matrix: the journal never fills the SD card (a display that keeps failing to start logs every try)\n"
           "[Journal]\nSystemMaxUse=48M\nRuntimeMaxUse=16M\n")


def cap_journal() -> bool:
    """Write journald's size limits (on the card and in memory) if they aren't there already. Only on a Pi (its
    firmware answers) as root, where journald is installed; it takes effect when the Pi next starts. Changes nothing
    else: an image that keeps the journal in memory keeps it there. True if the rule is in place."""
    from bongo import netname
    try:
        if not netname.can_manage_system() or read_throttled() is None:
            return False
    except OSError:   # a Pi whose firmware didn't answer: the next start tries again
        return False
    path = JOURNAL_RULE
    try:
        if not path.parent.parent.is_dir():   # no /etc/systemd: no journald to tell
            return False
        try:
            same = path.read_text() == JOURNAL
        except (OSError, ValueError):
            same = False
        if not same:
            path.parent.mkdir(exist_ok=True)
            durable.write_text(path, JOURNAL)
            log.info("%s", LOG["journal_capped"])
        return True
    except OSError as error:
        log.info("%s", LOG["journal_not_capped"].format(error=error))
        return False
