"""The Matrix's clock: whether the time is known yet, and setting it from a phone (council 8 Dec 2026, W2 D and W2b).

A Pi has no clock that keeps running while it is off. At start-up fake-hwclock puts back the time it last saved
(power-loss design: hourly, deploy/fake-hwclock), which is wrong by however long the Matrix was off, so that time
counts as **not set**. The time is set once it has come from the internet (the kernel's NTP state, read with
adjtimex: no process is started, so it can be asked every frame; or systemd-timesyncd's flag file), or once a paired
phone has set it during this boot. Both are remembered under /run, each mark tagged with the kernel's boot id (under
Docker /run outlives a power cut), so a restart of the display keeps them and a new boot doesn't; once the internet
has set it, it stays set for the boot.

Until then: the Clock styles show --:-- (bongo/modules/clock/common.py); a style that needs the time and can't show
dashes is swapped for one shared screen (``Style.needs_clock``, bongo/notset.py); and the sleep hours don't act: the
panel runs at its night brightness instead (bongo/schedule.py), and goes back to its hours, with a fade, the moment
the time is set (``stamp``). For the first ``GRACE_BOOT`` seconds after boot the digits count as known (an ordinary
online start gets its time meanwhile, so it doesn't flash --:--; none in offline mode, where no time is coming), but
no sleep decision is made on that time.
Only a Raspberry Pi is asked; anything else (a laptop, CI, the demo) keeps time and counts as set, and refuses a
phone's time. Setting the clock needs root; without it the Now page has no button.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import functools
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from bongo import notices

log = logging.getLogger("bongo.timesync")

GRACE_BOOT = 120.0   # s after boot the digits count as known (a Pi Zero 2 W boots, joins Wi-Fi and syncs in about this)
GRACE_START = 30.0   # ...counted from the start of the display where the boot time can't be read
JUMP = 60.0          # s the wall clock may move against the monotonic one before the schedule is looked at again
SYNCED = "/run/systemd/timesync/synchronized"   # systemd-timesyncd makes this once the time came from the internet
MARKS = Path("/run/bongo")                      # this boot's notes: clock-synced, clock-set-by-phone ("epoch monotonic")
BOOT_ID = "/proc/sys/kernel/random/boot_id"     # the kernel's id for this boot (the host's, under Docker too)
BUILT = dt.date(2026, 12, 8)   # this build's release (a phone's time before it is wrong); bumped with the version
YEARS_AHEAD = 5                # ...and a phone's time more than this many years after it is wrong too
MAX_ERROR = 16_000_000         # us: the kernel's estimated error at or past this means not synchronised (as timedated)


class _Timex(ctypes.Structure):   # struct timex (only maxerror is read; room to spare at the end)
    _fields_ = [("modes", ctypes.c_uint), ("offset", ctypes.c_long), ("freq", ctypes.c_long),
                ("maxerror", ctypes.c_long), ("esterror", ctypes.c_long), ("status", ctypes.c_int),
                ("constant", ctypes.c_long), ("precision", ctypes.c_long), ("tolerance", ctypes.c_long),
                ("time_sec", ctypes.c_long), ("time_usec", ctypes.c_long), ("tick", ctypes.c_long),
                ("ppsfreq", ctypes.c_long), ("jitter", ctypes.c_long), ("shift", ctypes.c_int),
                ("stabil", ctypes.c_long), ("jitcnt", ctypes.c_long), ("calcnt", ctypes.c_long),
                ("errcnt", ctypes.c_long), ("stbcnt", ctypes.c_long), ("tai", ctypes.c_int),
                ("spare", ctypes.c_int * 32)]


_libc: list = []


def kernel_synced() -> bool | None:
    """The kernel's word on whether NTP has set the clock (adjtimex, read only); None where it can't be asked."""
    try:
        if not _libc:
            _libc.append(ctypes.CDLL(None, use_errno=True))   # (the process's own C library: no lookup, no process)
        tx = _Timex()
        if _libc[0].adjtimex(ctypes.byref(tx)) < 0:
            return None
        return 0 <= tx.maxerror < MAX_ERROR
    except (OSError, AttributeError, ValueError):
        return None


@functools.lru_cache(maxsize=None)
def _on_a_pi(path: str = "/proc/device-tree/model") -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(40).startswith(b"Raspberry Pi")
    except OSError:
        return False


def _boot_id(path: str = BOOT_ID) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _uptime(path: str = "/proc/uptime") -> float | None:
    try:
        with open(path) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _can_set() -> bool:
    from bongo.netname import can_manage_system   # root on Linux, and not BONGO_OFFLINE
    return can_manage_system() and hasattr(time, "clock_settime")


def _set(epoch: float) -> None:
    time.clock_settime(time.CLOCK_REALTIME, epoch)


def _save_hwclock() -> None:
    """After the internet moved the clock back from a phone's time: save the corrected time for fake-hwclock now. (Its
    hourly save would overwrite the phone's later time anyway; this only closes that window of up to an hour, in which
    a power cut would bring the later time back.)"""
    if shutil.which("fake-hwclock"):
        try:
            subprocess.run(["fake-hwclock", "save", "force"], capture_output=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            log.info("couldn't save the corrected time for fake-hwclock: %s", error)


class Clock:
    def __init__(self, pi=_on_a_pi, kernel=kernel_synced, flag: str = SYNCED, marks: Path | None = MARKS,
                 uptime=_uptime, clock=time.monotonic, wall=time.time, can_set=_can_set, set_time=_set,
                 save=_save_hwclock, boot=_boot_id):
        self.pi, self.kernel, self.flag, self.marks, self.uptime = pi, kernel, flag, marks, uptime
        self.clock, self.wall, self.can_set, self.set_time, self.save = clock, wall, can_set, set_time, save
        self.boot = boot() if callable(boot) else boot
        self.offline = False   # offline mode (Settings > Wi-Fi; config.context_factory): no time is coming, so no grace
        self.started = clock()
        self.latched = self._read("clock-synced") is not None   # set by the internet during this boot
        phone = (self._read("clock-set-by-phone") or "").split()
        try:
            self.phone_at, self.phone_mono = float(phone[0]), float(phone[1])   # (wall, monotonic) when a phone set it
        except (IndexError, ValueError):
            self.phone_at = self.phone_mono = None
        if self.phone_mono is not None and self.phone_mono > clock():   # (a monotonic time ahead of now: another boot)
            self.phone_at = self.phone_mono = None
        self._last: bool | None = None   # the kernel's last real answer
        self._changes, self._was, self._offset = 0, None, wall() - clock()
        self._lock = threading.Lock()

    # -- this boot's notes, under /run (gone at the next boot) ----------------------------------------------
    def _read(self, name: str) -> str | None:
        """A mark's text, if it was written during this boot (its first line is the boot id)."""
        try:
            boot, _, text = (self.marks / name).read_text().partition("\n") if self.marks else ("", "", "")
        except OSError:
            return None
        return text if self.boot and boot == self.boot else None

    def _write(self, name: str, text: str) -> None:
        if self.marks and self.boot:
            try:
                self.marks.mkdir(parents=True, exist_ok=True)
                (self.marks / name).write_text(f"{self.boot}\n{text}")
            except OSError:
                pass   # (not root, or no /run: kept in memory for this start only)

    # -- what is known ---------------------------------------------------------------------------------------
    def synced(self) -> bool | None:
        """Whether the internet has set the time this boot: True, False, or None where it can't be told (not a Pi,
        or no answer yet). Cheap: no process is started."""
        if not self.pi():
            return None
        if self.latched:
            return True
        if os.path.exists(self.flag):
            said = True
        else:
            said = self.kernel()
            if said is None:
                return self._last   # (no answer this time: the last real one stands)
        self._last = said
        if said:
            self._latch()
        return said

    def _latch(self) -> None:
        with self._lock:
            if self.latched:
                return
            self.latched = True
        self._write("clock-synced", "")
        if self.phone_at is not None and self.phone_mono is not None:
            off = self.wall() - (self.phone_at + self.clock() - self.phone_mono)
            log.info("the internet set the clock: the phone's time was %+.0f s off", -off)
            if off < -60:   # (it moved back: fake-hwclock saved the phone's later time meanwhile)
                threading.Thread(target=self.save, daemon=True, name="fake-hwclock").start()
        else:
            log.info("the internet set the clock")

    def confirmed(self) -> bool:
        """Set (by the internet or a phone), or can't be told here: what sleep decisions go by (no grace)."""
        return self.phone_at is not None or self.synced() is not False

    def in_grace(self) -> bool:
        if self.offline:
            return False
        up = self.uptime()
        return up < GRACE_BOOT if up is not None else self.clock() - self.started < GRACE_START

    def known(self) -> bool:
        """What the digits go by: set, or the first moments after boot."""
        return self.confirmed() or self.in_grace()

    def stamp(self) -> int:
        """A number that changes when the time becomes set or not, or the wall clock jumps (an NTP step, a phone):
        the player looks at the sleep hours and brightness again at once when it does."""
        now, offset = self.confirmed(), self.wall() - self.clock()   # (outside the lock: ``synced`` may latch)
        with self._lock:
            if (self._was is not None and now != self._was) or abs(offset - self._offset) > JUMP:
                self._changes += 1
            self._was, self._offset = now, offset
            return self._changes

    # -- set from a phone ------------------------------------------------------------------------------------
    def set_from_phone(self, epoch) -> str | None:
        """Set the clock from a paired phone (``epoch``: its time, in seconds). None when done, else why not:
        "cant_tell" (not a Pi, or its sync state can't be read: never over a clock that may be right), "synced" (the
        internet's time is in charge), "bad" (not a believable time), "not_allowed" (not root here). Never touches
        the time zone: the Matrix keeps its own (Settings)."""
        if not self.pi():
            return "cant_tell"
        if self.latched or os.path.exists(self.flag):
            return "synced"
        said = self.kernel()   # (a fresh look: no earlier answer stands in for this one)
        if said is None:
            return "cant_tell"
        self._last = said
        if said:
            self._latch()
            return "synced"
        if not isinstance(epoch, (int, float)) or isinstance(epoch, bool) or (isinstance(epoch, float) and not math.isfinite(epoch)):
            return "bad"
        earliest = max(dt.datetime.combine(BUILT, dt.time(), dt.timezone.utc).timestamp(), self.wall() - 3600)
        latest = dt.datetime.combine(BUILT + dt.timedelta(days=366 * YEARS_AHEAD), dt.time(), dt.timezone.utc).timestamp()
        if not earliest <= epoch <= latest:   # (the restored time is a floor: the real time is never before it)
            return "bad"
        if not self.can_set():
            return "not_allowed"
        try:
            self.set_time(float(epoch))
        except (OSError, ValueError, OverflowError) as error:
            log.info("couldn't set the clock from a phone: %s", error)
            return "not_allowed"
        self.phone_at, self.phone_mono = float(epoch), self.clock()
        self._write("clock-set-by-phone", f"{self.phone_at} {self.phone_mono}")
        log.info("clock set from a phone to %s (until the internet confirms it)",
                 dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds"))
        return None

    def state(self) -> dict:
        """For the dashboard's Now page: known, how ("internet", "phone" or None), whether a phone may set it."""
        said = self.synced()
        how = "internet" if said else "phone" if self.phone_at is not None else None
        return {"known": self.known(), "how": how, "can_set": bool(said is False and self.can_set()),
                "phone_at": None if self.phone_at is None else round(self.phone_at * 1000)}


CLOCK = Clock()


def _safe(name: str, fallback):
    try:
        return getattr(CLOCK, name)()
    except Exception:   # noqa: BLE001 - a clock that can't say counts as set: never a false --:--, never a dim panel
        return fallback


def known() -> bool:
    """Whether the digits may show the time (set, or the first moments after boot); never raises."""
    return _safe("known", True)


def confirmed() -> bool:
    """Whether the time is set (internet or phone), or can't be told here; what the sleep hours go by; never raises."""
    return _safe("confirmed", True)


def stamp() -> int:
    """Changes when the time becomes set (or unset) or jumps; never raises."""
    return _safe("stamp", 0)


def check_image() -> None:
    """Logged once at start-up on a Pi without fake-hwclock (an OS-image item, deploy/fake-hwclock): after a power
    cut its clock starts from the image's build time instead of the last saved one."""
    if CLOCK.pi() and not shutil.which("fake-hwclock"):
        log.warning("fake-hwclock isn't installed: the clock isn't kept across power cuts (see deploy/fake-hwclock)")


def register(app, body) -> None:
    """The dashboard's routes: the state rides on /api/state; this sets the time from a paired phone (the
    dashboard's guard only lets paired browsers reach /api/)."""
    from flask import jsonify

    check_image()

    @app.post("/api/clock/set")
    def clock_set():
        ms = body().get("epoch_ms")
        if not isinstance(ms, (int, float)) or isinstance(ms, bool) or not abs(ms) < 1e15:   # (a huge int: refused
            why = "bad"                                                                      # before any sum)
        else:
            why = CLOCK.set_from_phone(ms / 1000)
        if why is None:
            return jsonify(ok=True, time=CLOCK.state())
        code = {"synced": 409, "cant_tell": 409, "bad": 400, "not_allowed": 403}[why]
        return jsonify(error=notices.DASHBOARD[f"clock_{why}"], time=CLOCK.state()), code
