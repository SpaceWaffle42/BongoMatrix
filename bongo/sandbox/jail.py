"""Starting an imported module's child process (``spawn``, in the Matrix) and closing it in (``enter``, in the
child, before any of the module's code runs).

On the Matrix the display runs as root (for the panel's pins), so a child can be shut in properly:
  - its own user (a number given at install, ``addons.uid_for``), no groups, no way back to root;
  - its own view of the files: /home, /root, /etc/bongo, /tmp and the Matrix's folder are emptied, and only
    Python, the bongo package, the fonts (not the pet art), the module's own folder (read-only) and its own
    data folder (writable) are put back;
  - its own network with nothing in it but a relay to the gate (``gate.py``), unless its owner unticked
    "Only allow the sites it lists" (then it has the Matrix's network, but still none of its files);
  - limits on memory, files and processes.
The hardware helper (``kind`` "helper", design: hardware-scoping.md section 3) is shut in the same way, with three
differences: its own user (``HELPER_UID``) whose only groups are the group numbers of the device files it is given
(so it works in Docker too, where those groups have no names); its own ``/dev`` holding only those device files
(``gpiochipN``, ``i2c-N``) plus ``null`` and ``urandom``; and no network at all (no relay, whatever ``net`` says).
Anywhere else (a computer running the tests, the demo) nothing is shut in: ``ENFORCED`` stays False, the child
still goes through the gate when it uses the usual web libraries, and the dashboard says sites aren't enforced.
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import resource
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]       # the Matrix's folder (the bongo package, resources, venv)
from bongo.paths import DATA as MATRIX_DATA      # noqa: E402  (its data: settings, sign-ins; elsewhere with BONGO_DATA)
ENFORCED = False                                 # in the child: set once it is shut in

CLONE_NEWNS, CLONE_NEWNET, CLONE_NEWPID = 0x00020000, 0x40000000, 0x20000000
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC, MS_REMOUNT, MS_BIND, MS_REC, MS_PRIVATE = 1, 2, 4, 8, 32, 4096, 16384, 1 << 18
MNT_DETACH = 2
SIOCSIFFLAGS, IFF_UP, IFF_LOOPBACK, IFF_RUNNING = 0x8914, 0x1, 0x8, 0x40
PR_SET_NO_NEW_PRIVS, PR_SET_PDEATHSIG = 38, 1
LIMITS = {resource.RLIMIT_AS: 512 << 20, resource.RLIMIT_NOFILE: 128, resource.RLIMIT_NPROC: 32,
          resource.RLIMIT_FSIZE: 64 << 20, resource.RLIMIT_CORE: 0}
NICE = 10                                        # how much less CPU priority a child has than the display
HELPER_UID = 60999                               # the hardware helper's own user: below every module's (61001-64999)
HELPER_DEVICE = re.compile(r"(gpiochip|i2c-)[0-9]{1,3}")   # the only device files the helper may be given
HELPER_ALWAYS = ("null", "urandom")              # ...and these two, always (the host's own, bound in)


def can_shut_in() -> bool:
    """Whether children are shut in here (root on Linux, unless the tests turn it off)."""
    return sys.platform.startswith("linux") and os.geteuid() == 0 and os.environ.get("BONGO_SANDBOX", "on") != "off"


def run_dir() -> Path:
    """Where the gate's socket lives (and, when shutting in, the scratch folder for each child's view)."""
    if can_shut_in():
        path = Path("/run/bongo-modules")
    else:
        path = Path(tempfile.gettempdir()) / f"bongo-modules-{os.getuid()}"
    path.mkdir(mode=0o755, parents=True, exist_ok=True)
    return path


def spawn(spec: dict) -> subprocess.Popen:
    """Start a child for one module. ``spec``: id, dir (its code), data (its writable folder), uid, net ("gate"
    or "open"), gate (the gate's socket). The child is sent ``spec`` first, then the usual messages. With ``kind``
    "helper" it is the hardware helper instead (no folder of its own; its user is always ``HELPER_UID``)."""
    from bongo.sandbox import wire

    shut = can_shut_in()
    spec = {**spec, "jail": shut, "root": str(ROOT)}
    helper = spec.get("kind") == "helper"         # the hardware helper (bongo/hardware/helper.py): no data folder
    if helper:
        spec.pop("data", None)
        data = Path(tempfile.gettempdir())
        boot = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from bongo.hardware.helper import main; main()"
    else:
        data = Path(spec["data"])
        data.mkdir(parents=True, exist_ok=True)
        if shut:
            os.chown(data, spec["uid"], spec["uid"])
            data.chmod(0o700)
        boot = f"import sys; sys.path.insert(0, {str(ROOT)!r}); from bongo.sandbox.host import main; main()"
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp" if shut or helper else str(data), "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    if not shut and "BONGO_FONTS" in os.environ:
        env["BONGO_FONTS"] = os.environ["BONGO_FONTS"]
    child = subprocess.Popen([sys.executable, "-I", "-c", boot], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=env, cwd="/" if shut or helper else str(data), close_fds=True,
                             start_new_session=True)
    wire.send(child.stdin, spec)
    return child


def _processes_of(uid: int):
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/status") as f:
                status = f.read()
        except OSError:
            continue
        uids = next((line.split()[1:] for line in status.splitlines() if line.startswith("Uid:")), [])
        state = next((line.split()[1] for line in status.splitlines() if line.startswith("State:")), "")
        if uids and int(uids[0]) == uid and state not in ("Z", "X"):   # (an ended one waiting to be tidied away)
            rss = next((int(line.split()[1]) for line in status.splitlines() if line.startswith("VmRSS:")), 0)
            yield int(entry.name), rss * 1024


def kill_user(uid: int) -> None:
    """End every process running as a module's user, or the hardware helper's (anything it started, however it was
    started). Any other user is never touched."""
    if not can_shut_in() or not _ours(uid):
        return
    import signal
    for _ in range(20):
        found = list(_processes_of(uid))
        if not found:
            return
        for pid, _ in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        import time
        time.sleep(0.05)


def memory_of(uid: int) -> int:
    """Bytes of memory in use by a module's user, or the hardware helper's (all its processes)."""
    return sum(rss for _, rss in _processes_of(uid)) if can_shut_in() and _ours(uid) else 0


def _ours(uid) -> bool:
    """A module's user (61000 and up) or the hardware helper's (``HELPER_UID``): the only users these may act on."""
    return isinstance(uid, int) and not isinstance(uid, bool) and (uid >= 61000 or uid == HELPER_UID)


MOST_ENTRIES = 20000                             # files and folders a module's data folder may hold (millions of empty ones
#                                                  would use up the card's inodes, whatever their bytes)


def disk_of(folder: str, enough: int | None = None) -> int:
    """Bytes of files under a module's data folder. With ``enough`` it stops counting once past that many bytes, or
    once the folder holds more than ``MOST_ENTRIES`` files and folders (then it reports more than ``enough``)."""
    total, seen, todo = 0, 0, [folder]
    while todo:
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if enough is not None and seen > MOST_ENTRIES:   # (inside the folder: one flat one of millions stops here)
                        return max(total, enough + 1)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            todo.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
        if enough is not None and total > enough:
            break
    return total


def empty(folder: str) -> None:
    """Delete everything in a module's data folder (the folder itself stays, with its owner)."""
    import shutil
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
    except OSError:
        pass


# -- in the child ----------------------------------------------------------------------------------------
_libc = None


def _call(name, *args):
    global _libc
    _libc = _libc or ctypes.CDLL(None, use_errno=True)
    if getattr(_libc, name)(*args) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"{name}: {os.strerror(err)}")


def _mount(src, target, fstype, flags, data=None):
    enc = lambda s: None if s is None else str(s).encode()   # noqa: E731
    try:
        _call("mount", enc(src), enc(target), enc(fstype), ctypes.c_ulong(flags), enc(data))
    except OSError as error:
        raise OSError(error.errno, f"{error.strerror} ({target})") from None


MASKED = ("/proc/interrupts",       # which hardware is busy, and how often (a timing side channel, and what's wired up)
          "/proc/device-tree",      # the board's description (model, serial number); a link into /sys on a Pi
          "/proc/softirqs")         # per-CPU counts of kernel work (timer, network, block...): a timing side channel; nothing reads it
# (not /proc/stat and /proc/cpuinfo: Python, numpy and Pillow read them to size themselves, and /dev is as it was.
# /proc/stat is not emptied but frozen: see ``_freeze_stat``)


COUNTED = (b"intr", b"softirq")         # the lines of /proc/stat that count interrupts (per IRQ number, per kind of kernel work)


def _zeroed(text: bytes) -> bytes:
    """/proc/stat with every count on its ``intr`` and ``softirq`` lines set to 0 (the number of fields is kept). Each
    child takes its own snapshot, so one that was restarted could otherwise take the difference between two
    snapshots and see which IRQ (another module's button) had fired in between. The ``cpu`` lines and the rest stay."""
    out = []
    for line in text.split(b"\n"):
        head, _, rest = line.partition(b" ")
        out.append(b" ".join([head] + [b"0"] * len(rest.split())) if head in COUNTED else line)
    return b"\n".join(out)


def _freeze_stat(path="/proc/stat", scratch="/dev/shm") -> None:
    """Show a copy of ``path`` (``/proc/stat``) taken now, that never changes, in this child's own view. Its
    ``intr`` and ``softirq`` lines count every interrupt, so they would show a button pressed on another module's
    device: their counts are zeroed (``_zeroed``). The rest (the CPU lines) is what libraries read to size
    themselves, and stays in the right shape. Run with a fresh /proc
    mounted, before the change of user. If it can't be done the file is emptied instead (never left live)."""
    try:
        with open(path, "rb") as f:
            data = _zeroed(f.read())
        fd, copy = tempfile.mkstemp(prefix=".stat", dir=scratch)    # (the child's own empty scratch, gone with it; not a memfd: the kernel won't bind those)
        try:
            os.write(fd, data)
            os.fchmod(fd, 0o444)
            _mount(copy, path, None, MS_BIND)
            _mount(None, path, None, MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_RDONLY)
        finally:
            os.close(fd)
            os.unlink(copy)                      # (what is mounted stays; the name goes, so the module never sees it)
    except OSError:
        _mask((path,))


def _mask(paths=MASKED) -> None:
    """Show nothing of each of ``paths`` (in this child's own view of the system): a file reads as empty, a folder is
    empty. A link is followed, so on a Pi what /proc/device-tree points to is what is covered. Run with a fresh
    /proc mounted, before the change of user. One that isn't there, or can't be covered, is left (they're a
    courtesy against prying, not what keeps a module in)."""
    for path in paths:
        real = os.path.realpath(path)
        try:
            if os.path.isdir(real):
                _mount("tmpfs", real, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC | MS_RDONLY, "size=4k,mode=555")
            elif os.path.isfile(real):
                _mount("/dev/null", real, None, MS_BIND)
        except OSError:
            pass


def _views(spec: dict) -> list[tuple[str, str, bool]]:
    """(from, to, writable) for everything a child may see of the Matrix's own files."""
    root = Path(spec["root"])
    out = [(str(root / "bongo"), str(root / "bongo"), False)]
    resources = root / "resources"
    if resources.is_dir():                     # the fonts and the like, never the pet art (not a module's to read)
        out += [(str(p), str(p), False) for p in sorted(resources.iterdir()) if p.is_dir() and p.name != "pet"]
    prefix = Path(sys.prefix)
    if prefix != Path(sys.base_prefix) or str(prefix).startswith(("/home", "/root")):
        out.append((str(prefix), str(prefix), False))   # the venv (Pillow and the rest)
    if os.path.isdir(KEPT_OF_SYS):             # /sys is emptied (``_hidden``): only the CPU's own facts (count, caches) are put back
        out.append((KEPT_OF_SYS, KEPT_OF_SYS, False))
    if spec.get("dir"):                        # (the hardware helper has no folder of a module's own)
        out.append((spec["dir"], spec["dir"], False))
    if spec.get("data"):
        out.append((spec["data"], spec["data"], True))
    if spec.get("gate") and spec.get("kind") != "helper":   # the gate's socket alone (reaching it; it checks who's asking)
        out.append((spec["gate"], spec["gate"], False))
    if spec.get("hardware") and spec.get("kind") != "helper" and os.path.exists(spec["hardware"]):
        out.append((spec["hardware"], spec["hardware"], False))   # the hardware broker's socket (it checks who's asking)
    return out


def _hidden(spec: dict) -> list[str]:
    """Folders emptied in a child's view (anything kept is put back by ``_views``)."""
    paths = ["/home", "/root", "/etc/bongo", "/var/lib/bongo", spec["root"], str(MATRIX_DATA),
             *([str(Path(spec["data"]).parent)] if spec.get("data") else []),
             "/boot", "/mnt", "/media",                  # the boot partition (world-readable: setup files can be on it), mounted cards
             "/sys",                                        # sensors the kernel publishes (1-Wire, i2c, hwmon, CPU temperature)
             "/run", "/var/run", "/var/lib/dbus",           # the host's sockets (D-Bus, journald...): none reachable
             "/tmp", "/var/tmp", "/dev/shm", "/run/lock"]  # shared places to write: each child gets empty ones
    out = []
    for p in sorted({os.path.realpath(p) for p in paths}, key=len):
        if os.path.isdir(p) and not any(p == h or p.startswith(h + "/") for h in out):
            out.append(p)
    return out


def _loopback_up():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        import fcntl
        fcntl.ioctl(s, SIOCSIFFLAGS, struct.pack("16sH14x", b"lo", IFF_UP | IFF_LOOPBACK | IFF_RUNNING))


KEPT_OF_SYS = "/sys/devices/system"             # (cpu, node...: what libraries read to size themselves; no sensors)
SCRATCH = ("/tmp", "/var/tmp", "/dev/shm")       # a child's own small places to write (empty, and gone with it)


def helper_devices(names, dev: str = "/dev") -> dict:
    """The device files the hardware helper is given: {name: path} for each of ``names`` that is a ``gpiochipN`` or
    ``i2c-N`` and is a character device under ``dev``. Any other name raises ValueError; one that isn't there (I2C
    off, no such chip) is left out, and the helper reports it unavailable."""
    out = {}
    for name in names:
        if not isinstance(name, str) or not HELPER_DEVICE.fullmatch(name):
            raise ValueError(f"not a device the hardware helper may have: {name!r}")
        path = os.path.join(dev, name)
        try:
            if stat.S_ISCHR(os.stat(path).st_mode):
                out[name] = path
        except OSError:
            continue
    return out


def _hold_devices(spec: dict) -> list:
    """(name, O_PATH fd, group) for each device file the helper is given, plus ``null`` and ``urandom``. Held before
    /dev is replaced. Only character devices with an allowed name, at a path of that same name (never /dev/kmsg
    bound in as "gpiochip9"); anything else is left out (fails closed)."""
    wanted = []
    for name, path in (spec.get("devices") or {}).items():
        if not (isinstance(name, str) and HELPER_DEVICE.fullmatch(name)
                and isinstance(path, str) and os.path.basename(path) == name):
            logging.getLogger("bongo.sandbox").warning("hardware helper: not given %r (from %r)", name, path)
            continue
        wanted.append((name, path))
    held = []
    for name, path in wanted + [(name, f"/dev/{name}") for name in HELPER_ALWAYS]:
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)   # (a link is never followed: it is left out below)
        except OSError:
            continue
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode):
            os.close(fd)
            continue
        held.append((name, fd, info.st_gid))
    return held


def _own_dev(held: list) -> list:
    """Replace /dev with a read-only one holding only ``held`` (bound in: the real device files, so their owner, group
    and mode are the host's). Run with a fresh /proc mounted, before the change of user. Gives back the group numbers
    of the given device files (never 0: a device only root's group may open stays shut)."""
    _mount("tmpfs", "/dev", "tmpfs", MS_NOSUID | MS_NOEXEC, "size=4k,mode=755")
    groups = set()
    for name, fd, gid in held:
        target = f"/dev/{name}"
        Path(target).touch()
        _mount(f"/proc/self/fd/{fd}", target, None, MS_BIND)
        _mount(None, target, None, MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NOEXEC)
        os.close(fd)
        if name not in HELPER_ALWAYS and gid != 0:
            groups.add(gid)
    _mount(None, "/dev", None, MS_REMOUNT | MS_NOSUID | MS_NOEXEC | MS_RDONLY)
    return sorted(groups)


def _shut_in(spec: dict) -> None:
    helper = spec.get("kind") == "helper"        # the hardware helper: its own /dev, device groups, never a network
    gate = spec.get("net") == "gate" and not helper
    _call("unshare", CLONE_NEWNS | CLONE_NEWPID | (CLONE_NEWNET if gate or helper else 0))
    # Its own process list: this process stays outside, waiting; the module runs in a child that is the first
    # process of the new list. When the Matrix stops this one, the kernel ends every process the module made.
    pid = os.fork()
    if pid:
        _, status = os.waitpid(pid, 0)
        os._exit(os.waitstatus_to_exitcode(status) & 0xFF)
    _mount(None, "/", None, MS_REC | MS_PRIVATE)
    devices = _hold_devices(spec) if helper else []   # (held now: where they are may be emptied below)
    stage = Path(spec["stage"])                 # an empty folder made by the Matrix, for this moment only
    _mount("tmpfs", stage, "tmpfs", MS_NOSUID | MS_NODEV, "size=1m,mode=755")
    views = _views(spec)
    folders = [os.path.isdir(src) for src, _, _ in views]   # (asked now: once hidden, they can't be seen)
    held = []
    for k, (src, _, _) in enumerate(views):     # hold on to each, before the folders they're in are emptied
        target = stage / str(k)
        if folders[k]:
            target.mkdir()
        else:
            target.touch()
        _mount(src, target, None, MS_BIND | MS_REC)
        held.append(os.open(target, os.O_PATH | (os.O_DIRECTORY if folders[k] else 0)))
    for path in _hidden(spec):
        mode = "1777" if path in SCRATCH else "755"
        _mount("tmpfs", path, "tmpfs", MS_NOSUID | MS_NODEV, f"size=16m,mode={mode}")
    for fd, folder, (_, dst, writable) in zip(held, folders, views):
        if folder:
            os.makedirs(dst, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            Path(dst).touch()
        _mount(f"/proc/self/fd/{fd}", dst, None, MS_BIND | MS_REC)
        _mount(None, dst, None, MS_BIND | MS_REMOUNT | MS_NOSUID | MS_NODEV | (0 if writable else MS_RDONLY))
        os.close(fd)
    try:
        _call("umount2", str(stage).encode(), MNT_DETACH)
    except OSError:
        pass                                    # (emptied with the folder it's in: nothing to see)
    _mount("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC)   # only its own processes
    _freeze_stat()
    _mask()
    groups = _own_dev(devices) if helper else []
    if gate:
        _loopback_up()
    try:                                        # short of memory, the kernel ends the module first, not the Matrix
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass
    uid = HELPER_UID if helper else int(spec["uid"])   # (the helper is always its own user, never a module's)
    os.setgroups(groups)                        # (a module: none; the helper: its device files' groups only)
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    _call("prctl", PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    _call("prctl", PR_SET_PDEATHSIG, 9, 0, 0, 0)          # (after the change of user, which clears it)
    for which, most in LIMITS.items():
        resource.setrlimit(which, (most, most))
    os.chdir(spec["data"] if spec.get("data") else "/tmp")
    os.environ["HOME"] = os.environ["TMPDIR"] = "/tmp"


def enter(spec: dict) -> None:
    """Called first thing in the child, before the module's code is loaded."""
    global ENFORCED
    try:                                        # below the display: a module that spins can't slow the panel's frames
        os.nice(NICE)
    except OSError:
        pass
    if spec.get("jail"):
        _shut_in(spec)
        ENFORCED = True
    else:
        os.environ["TMPDIR"] = spec.get("data") or tempfile.gettempdir()   # (the helper has no data folder)
    if spec.get("net") == "gate" and spec.get("kind") != "helper":   # (the helper never has a way out)
        relay(spec["gate"], spec["id"])


def relay(gate_path: str, module_id: str) -> int:
    """A web proxy on the child's own 127.0.0.1 that hands every connection to the gate, so the usual web
    libraries (urllib, requests) just work. Shut in, it's the only way out: anything else finds no network."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    port = server.getsockname()[1]

    def pipe(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def handle(client):
        try:
            out = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            out.connect(gate_path)
            out.sendall(f"BONGO {module_id}\n".encode())
        except OSError:
            client.close()
            return
        try:
            threading.Thread(target=pipe, args=(out, client), daemon=True).start()
        except RuntimeError:                    # no room for another thread (the process limit): this one is turned away
            client.close(), out.close()
            return
        pipe(client, out)
        client.close(), out.close()

    def accept():
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            try:
                threading.Thread(target=handle, args=(client,), daemon=True).start()
            except RuntimeError:                # no room for another thread: turn this one away and keep accepting
                client.close()
                time.sleep(0.1)

    threading.Thread(target=accept, daemon=True, name="gate-relay").start()
    url = f"http://127.0.0.1:{port}"
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ[name] = url
    for name in ("NO_PROXY", "no_proxy"):
        os.environ.pop(name, None)
    return port
