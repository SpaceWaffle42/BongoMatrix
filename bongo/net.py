"""Staying connected: the Matrix keeps to its saved Wi-Fi, and opens setup only as a last resort.

Raspberry Pi OS runs NetworkManager, which already reconnects to saved networks by itself; this
adds what it doesn't do (see the Wi-Fi proposal, "Staying connected"):

- **connected** -> the link drops -> **connecting**: keep nudging the strongest saved network in range.
- **connecting** for ``SETUP_AFTER`` (5 min), or nothing saved at all -> **setup**: a WPA2 hotspot
  ``Matrix-Setup-xxxx`` with a fresh password each time (the setup page and panel screens use it).
- **setup**: every ``RECHECK`` (2 min) look for a saved network; back to **connecting** as soon as one
  is in range, or after ``SETUP_IDLE`` (15 min) with nobody using setup. So a power cut, a slow router
  or a shop's unattended panel never leaves it stuck in setup.
- A cable (Ethernet) counts as connected: setup never opens while one is plugged in.
- **joining**: the setup page asked to join a network. Setup closes, it tries, and only a network that
  works is kept; on failure setup reopens with the same name and password (phones rejoin by themselves)
  and the page says why.
- While setup is open, every name looked up on the hotspot answers with the Matrix (a dnsmasq rule for
  NetworkManager's shared connections), so a phone that joins pops up the setup page by itself.

Every call to NetworkManager goes through ``run`` (``nmcli``), so the tests drive the whole thing
with a fake NetworkManager and a fake clock.
"""
from __future__ import annotations

import glob
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

from bongo import durable

log = logging.getLogger("bongo.net")

SETUP_AFTER = 5 * 60     # trying saved networks this long before setup opens
SETUP_AFTER_NEW = 90     # ...on a Matrix no browser has paired with yet: someone is setting it up, and its saved
                         # network (one put in the image, a typo in Raspberry Pi Imager) isn't going to turn up
SETUP_IDLE = 15 * 60     # setup closes after this long with nobody using it
RECHECK = 2 * 60         # while setup is open: look for a saved network this often
NUDGE = 60               # while connecting: ask NetworkManager to try the strongest saved network
TICK = 5
HOTSPOT = "bongo-setup"  # NetworkManager's name for the setup hotspot connection
SETUP_ADDRESS = "10.42.0.1"   # NetworkManager's address for itself on a shared (hotspot) connection
SETUP_SUBNET = "10.42.0.0/24"
CAPTIVE = "/etc/NetworkManager/dnsmasq-shared.d/bongo-setup.conf"
AWAKE = "/etc/NetworkManager/conf.d/bongo-wifi-awake.conf"   # Wi-Fi power saving off (``wifi_awake``)
JOIN_WAIT = 50          # s NetworkManager may take to join a network from the setup page
JOIN_LIMIT = 3 * 60     # a join still going after this long is given up (setup reopens)
SEEN_WAIT = 15          # s to wait for a network to show in the list once the hotspot has gone (the radio turns round)
OFFLINE_WINDOW = 5 * 60  # offline mode: setup stays open this long after the Matrix starts, then closes for good
OFFLINE_OPEN_AFTER = 30  # ...opening once it has had this long to find a saved network
NOTICE = 6               # s a one-off message (setup closed, offline mode off) stays on the panel
LEASES = "/var/lib/NetworkManager/dnsmasq-*.leases"   # who has joined the setup hotspot (its DHCP leases)
SETUP_RETRY = 60        # s between tries to open setup Wi-Fi after it wouldn't start (the panel counts down to the next)
FIRST_RETRY = 10        # s before the second try, after the first fails (the radio may still be coming up: nothing said yet)
NO_ADAPTER_LOOKS = 3    # empty adapter lists, NO_ADAPTER_APART s or more apart, before "no Wi-Fi adapter" is said (about
NO_ADAPTER_APART = 10   # 20 s: at start-up NetworkManager may list the board's own wlan0 a moment late)
CONFIGS = ("/boot/firmware/config.txt", "/boot/config.txt")   # where dtoverlay=disable-wifi switches the board's own off
MODEL = "/proc/device-tree/model"   # the board, e.g. "Raspberry Pi Zero 2 W Rev 1.0"
ONBOARD = ("Zero W", "Zero 2 W", "3 Model B", "3 Model A Plus", "4 Model B", "400", "5 Model B", "500")   # boards with Wi-Fi of their own
ADAPTERS_AGE = 10       # s the list of Wi-Fi adapters is kept before it's asked for again (the setup page asks every 3 s)
# The setup hotspot is plain WPA2 with AES and no protected management frames: NetworkManager's own defaults
# (it offers WPA3 and PMF where it thinks it can) make many phones answer "incorrect password".
HOTSPOT_SECURITY = ("wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp",
                    "wifi-sec.group", "ccmp", "wifi-sec.pmf", "disable")
COUNTRIES = ("GB", "IE", "US", "CA", "AU", "NZ", "DE", "FR", "ES", "IT", "NL", "BE", "PT", "SE", "NO", "DK",
             "FI", "PL", "AT", "CH", "JP", "IN", "ZA", "AE", "SG")
WORDS = ("kite", "lamp", "moss", "pier", "reef", "sand", "tide", "wave", "palm", "star", "neon", "fern")


def nmcli(*args: str, timeout: float = 40) -> str:
    try:
        out = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"nmcli {args[0]} timed out") from None
    except OSError as error:   # nmcli itself can't be run: the same kind of failure as any other, not a crash of the caller's thread
        raise RuntimeError(f"nmcli {args[0]} couldn't run ({error.strerror or type(error).__name__})") from None
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip() or f"nmcli {args[0]} failed")
    return out.stdout


def fields(line: str) -> list[str]:
    """One line of ``nmcli -t`` output: ``:``-separated, with ``\\:`` for a colon inside a field."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def setup_password(rng=secrets) -> str:
    """Easy to read off a panel and type on a phone: ``kite-4729`` (WPA2 wants at least 8)."""
    return f"{rng.choice(WORDS)}-{rng.randbelow(9000) + 1000}"


@dataclass
class Network:
    ssid: str
    signal: int = 0
    secure: bool = True
    saved: bool = False
    active: bool = False
    bands: tuple = ()      # "2.4" and/or "5": what it was heard on
    device: str = ""       # the Wi-Fi adapter that hears it best
    devices: tuple = ()    # every adapter that hears it: one on 5 GHz first, then the strongest


@dataclass
class Status:
    state: str = "starting"            # starting | connected | connecting | setup
    ssid: str | None = None            # the Wi-Fi it's on (None on a cable or off)
    wired: bool = False
    since: float = 0.0
    hotspot: dict | None = None        # {"ssid", "password"} while setup is open
    note: str = ""
    bands: tuple = ("2.4",)            # what the Wi-Fi chip can do ("5" too on a Pi 3B+/4/5)

    error: str = ""                    # why the last join from the setup page failed
    joining: str | None = None         # the network it's trying while state is "joining"
    retype: str | None = None          # a saved network whose saved password was refused: the setup page asks for it
    scanning: bool = False             # setup's hotspot is briefly off while it looks around
    offline: bool = False              # offline mode is on (Settings > Wi-Fi)
    offline_left: int = 0              # s until the setup hotspot closes for good, while it is open in offline mode
    notice: tuple = ()                 # a one-off message for the panel (lines), shown until ``notice_until``
    notice_until: float = 0.0
    problem: str = ""                  # why setup can't open: "no_adapter" or "setup_failed" (the panel says so until
    #                                    it is online or setup opens; never in offline mode)
    retry_at: float = 0.0              # (clock) when setup is tried again after it wouldn't start
    onboard: bool = False              # the board has Wi-Fi of its own (the panel's advice: restart, not plug one in)

    def public(self) -> dict:
        return {"state": self.state, "ssid": self.ssid, "wired": self.wired, "since": self.since,
                "hotspot": self.hotspot, "note": self.note, "bands": list(self.bands),
                "error": self.error, "joining": self.joining, "scanning": self.scanning, "retype": self.retype,
                "offline": self.offline, "offline_left": self.offline_left}


def band_of(freq: str) -> str:
    """"2.4" or "5" from nmcli's FREQ ("2437 MHz"); "" for anything else (6 GHz, or not given)."""
    digits = re.match(r"\d+", (freq or "").strip())
    mhz = int(digits.group()) if digits else 0
    return "2.4" if 2300 <= mhz < 2600 else "5" if 4900 <= mhz < 5900 else ""


def onboard_wifi(path: str = MODEL, configs=CONFIGS) -> bool:
    """Whether this board has Wi-Fi of its own (a Pi Zero 2 W, 3, 4, 400, 5) that is meant to be on: then no adapter
    at all means the onboard one has failed (firmware, a blocked radio, power) and a restart is the fix, not plugging
    one in. Switched off on purpose (``dtoverlay=disable-wifi`` in config.txt) it doesn't count: plug one in."""
    try:
        with open(path, "rb") as f:
            model = f.read(200).rstrip(b"\0").decode("ascii", "replace")
    except OSError:
        return False
    if not (model.startswith("Raspberry Pi") and any(f" {kind}" in model for kind in ONBOARD)):
        return False
    for config in configs:
        try:
            with open(config, encoding="utf-8", errors="replace") as f:
                if any(re.match(r"\s*dtoverlay\s*=\s*(pi3-)?disable-wifi\b", line) for line in f):
                    return False
        except OSError:
            continue
    return True


def adapter_kind(dev: str, sysfs: str = "/sys/class/net") -> str:
    """"usb" for a USB Wi-Fi adapter, "onboard" for the Pi's own chip (it sits on the SD/MMC bus), else "wifi"."""
    try:
        path = os.path.realpath(f"{sysfs}/{dev}")
    except OSError:
        return "wifi"
    return "usb" if "/usb" in path else "onboard" if "mmc" in path else "wifi"


def current_country(run=subprocess.run) -> str | None:
    """The Wi-Fi country already set (by Raspberry Pi Imager, raspi-config or this), or None."""
    import re
    for cmd in (["raspi-config", "nonint", "get_wifi_country"], ["iw", "reg", "get"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            out = run(cmd, check=True, capture_output=True, text=True, timeout=10).stdout or ""
        except (OSError, subprocess.SubprocessError):
            continue
        if cmd[0] == "raspi-config":   # just the code, or nothing
            codes = [out.strip()] if re.fullmatch(r"[A-Z]{2}", out.strip()) else []
        else:                          # only "country XX:" lines; never flag words such as NO-IR or AUTO-BW
            codes = re.findall(r"^country ([A-Z0-9]{2}):", out, re.M)
        codes = [c for c in codes if c.isalpha() and c not in ("00", "99")]
        if codes:
            return codes[0]
    return None


def apply_country(code: str, run=subprocess.run) -> bool:
    """Set the Wi-Fi country (the radio's legal channels; Raspberry Pi OS keeps Wi-Fi switched off
    until one is set) with ``iw``, for as long as this boot lasts: the display sets it again at every start
    from the config, and ``unblock_radio`` switches the radio on. Never ``raspi-config``: on Bookworm it
    also rewrites cmdline.txt on the boot partition, and a power cut there can leave a Pi that won't boot
    (the image puts a default country in cmdline.txt when it's built). Root only."""
    from bongo.netname import can_manage_system
    code = (code or "").upper()
    if len(code) != 2 or not code.isalpha() or not can_manage_system() or not shutil.which("iw"):
        return False
    try:
        run(["iw", "reg", "set", code], check=True, capture_output=True, timeout=30)
        return True
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("couldn't set the Wi-Fi country to %s: %s", code, error)
        return False


def unblock_radio(run=subprocess.run) -> None:
    """Switch the Wi-Fi radio on if something left it blocked (an image with a country set but the radio still
    off: nothing else unblocks it, and the setup hotspot can then never start)."""
    if shutil.which("rfkill"):
        try:
            run(["rfkill", "unblock", "wifi"], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            log.info("couldn't unblock the Wi-Fi radio: %s", error)


def valid_join(ssid: str, password: str) -> str | None:
    """What's wrong with a network name and password from the setup page, or None."""
    if not ssid or len(ssid.encode()) > 32:
        return "A network name is 1 to 32 characters."
    if password and not (8 <= len(password) <= 63 or (len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password))):
        return "A Wi-Fi password is 8 to 63 characters."
    if any(ord(c) < 32 for c in ssid + password):
        return "That has a character a Wi-Fi name or password can't."
    return None


def plain_reason(error: str) -> str:
    """nmcli's error as something to tell a person."""
    low = error.lower()
    if "secrets were required" in low or "802-1x" in low or "password" in low or "psk" in low:
        return "the password wasn't accepted"
    if "no network with ssid" in low or "not found" in low or "could not be found" in low:
        return "the Matrix can't see that network from here"
    if "ip configuration" in low or "dhcp" in low:
        return "it joined, but the network didn't give it an address (the router may only allow devices it knows)"
    if re.search(r"\bsae\b|\bwpa3\b", low):
        return "the network's security type (probably WPA3 only) isn't one this Matrix's Wi-Fi can use"
    if "key-mgmt" in low:   # nmcli couldn't see the network's security when it made the profile
        return "the Matrix couldn't tell what security that network uses (try again, or check the name)"
    if "timeout" in low or "timed out" in low:
        return "the network didn't answer in time"
    return "the network wouldn't let it join"


def _differs(target, rule: str) -> bool:
    """Whether ``target`` needs writing: it isn't there, says something else, or isn't text any more."""
    try:
        return not target.exists() or target.read_text() != rule
    except ValueError:   # (UnicodeDecodeError: a damaged file is rewritten, never a reason to fail to start)
        return True


def captive_rule(path: str = CAPTIVE) -> bool:
    """Every name looked up on the setup hotspot answers with the Matrix (phones then show the setup page)."""
    rule = f"# Bongo Matrix: while setup is open, every name answers with the Matrix\naddress=/#/{SETUP_ADDRESS}\n"
    try:
        from pathlib import Path
        target = Path(path)
        if not target.parent.is_dir():
            return False
        if _differs(target, rule):
            durable.write_text(target, rule)
        return True
    except OSError:
        return False


def wifi_awake(path: str = AWAKE, run=subprocess.run, device: str = "wlan0") -> bool:
    """Turn the Wi-Fi chip's power saving off, now and for every network joined later. With it on (the Pi's
    default), the chip dozes between beacons and misses broadcasts: a phone can't find or reach the Matrix
    (its name, and often its address) while a PC that already knew it still can. A Matrix is always plugged
    in, so it has nothing to save. Root only."""
    rule = "# Bongo Matrix: keep the Wi-Fi awake (power saving drops broadcasts: phones lose the Matrix)\n" \
           "[connection]\nwifi.powersave = 2\n"
    try:
        from pathlib import Path
        target = Path(path)
        if not target.parent.is_dir():
            return False
        if _differs(target, rule):
            durable.write_text(target, rule)    # (NetworkManager reads it when it next joins a network)
    except OSError:
        return False
    if shutil.which("iw"):             # the network it's on now, without dropping it
        try:
            run(["iw", "dev", device, "set", "power_save", "off"], check=True, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("couldn't turn Wi-Fi power saving off: %s", error)
    return True


class Manager:
    """The connection state machine. ``tick()`` every few seconds (``run`` does it on a thread)."""

    def __init__(self, suffix: str, run=nmcli, clock=time.monotonic, password=setup_password, settle: float = 2.0,
                 country=apply_country, unblock=unblock_radio, settled=lambda: True):
        self.settled = settled             # whether a browser has ever paired (else setup opens sooner)
        self.suffix, self.run, self.clock, self.password, self.settle = suffix, run, clock, password, settle
        self.country, self.unblock = country, unblock
        self._radio_on = False             # the radio has been switched on once (``wake_radio``)
        self._ssids: tuple = ((), {}, {})  # (saved connection names, network -> connection, connection -> network)
        self.status = Status(since=clock())
        self.last_nudge = self.last_check = self.last_used = -1e9
        self._lock = threading.RLock()
        self.wifi = None
        self.adapter = ""                  # the Wi-Fi adapter chosen in Settings ("": the one that hears the network best)
        self._heard: dict[str, Network] = {}   # networks the last look for a join saw, by name
        self._adapters: tuple = (-1e9, [])     # (when the adapters were asked for, the answer)
        self.nearby: list[Network] = []   # the last scan before or during setup (the setup page's list)
        self._join_id = 0                  # which try is current: a stale one never touches the state
        self._setup_pw: str | None = None  # one password for a whole setup session
        # offline mode (Settings > Wi-Fi): for a Matrix going where there's no internet. Setup opens for ``OFFLINE_WINDOW``
        # after it starts, then closes and stays closed, so no connect screen keeps coming back.
        self.offline_mode, self.offline_retry = False, True
        self.wifi_once = False             # it has been on a Wi-Fi network (a cable doesn't count): offline mode is allowed
        self.window_until = clock() + OFFLINE_WINDOW   # (a restart always opens a new one; so does Reopen setup)
        self.on_wifi = None                # called once when it first joins a Wi-Fi network
        self.on_offline_off = None         # called when someone using setup switches offline mode off
        self.leases = LEASES
        self._opened_wall = 0.0            # (wall clock) when the hotspot last opened: older leases are from before
        self._radio_off = False            # we switched the Wi-Fi radio off (offline mode without reconnecting)
        self._empty: list[float] = []      # when no Wi-Fi adapter was listed (looks NO_ADAPTER_APART apart) since there was one
        self._fails = 0                    # setup Wi-Fi starts that failed in a row
        self._next_try = 0.0               # (clock) setup isn't tried again before this
        self._said = ""                    # the problem logged (once: "no_adapter" or "setup_failed")

    # -- what NetworkManager knows -------------------------------------------------------------
    def devices(self) -> list[tuple[str, str, str]]:
        return [tuple(fields(ln)[:3]) for ln in self.run("-t", "-f", "DEVICE,TYPE,STATE", "device").splitlines() if ln]

    def wifi_uuids(self) -> set[str]:
        """The ids of the saved Wi-Fi connections (a try's new one is told apart from older ones by these)."""
        out = set()
        for ln in self.run("-t", "-f", "UUID,TYPE", "connection", "show").splitlines():
            uuid, kind = (fields(ln) + ["", ""])[:2]
            if kind in ("802-11-wireless", "wifi") and uuid:
                out.add(uuid)
        return out

    def saved(self) -> list[str]:
        """Saved Wi-Fi networks (connection names; NetworkManager names them after the network)."""
        out = []
        for ln in self.run("-t", "-f", "NAME,TYPE", "connection", "show").splitlines():
            name, kind = (fields(ln) + ["", ""])[:2]
            if kind in ("802-11-wireless", "wifi") and name != HOTSPOT:
                out.append(name)
        return out

    def saved_list(self) -> list[dict]:
        """The saved networks for Settings > Wi-Fi, one each: its name, the connections saved for it (two for one
        network happen: Raspberry Pi Imager's "preconfigured" and one joined from setup), and whether the
        Matrix is on it now."""
        on = self.status.ssid if self.status.state == "connected" else None
        out: dict[str, dict] = {}
        for name, ssid in self.network_of().items():
            out.setdefault(ssid, {"ssid": ssid, "names": [], "current": ssid == on})["names"].append(name)
        return list(out.values())

    def forget(self, ssid: str) -> bool:
        """Settings > Wi-Fi > Forget: delete every connection saved for the network ``ssid``, so the Matrix never
        joins it again (a dev network, an old router). The one it's on now can go too: it leaves it, joins
        another saved network in range, or opens setup (straight away if none is left, else after
        ``SETUP_AFTER``). False: nothing saved for it. Not while it's trying a network from the setup page
        (``RuntimeError``: NetworkManager refused)."""
        with self._lock:
            if self.status.state == "joining":
                raise RuntimeError("It's trying a network from the setup page. Give it a minute.")
            names = {n for n, s in self.network_of().items() if s == ssid}
            if not names:
                return False
            for ln in self.run("-t", "-f", "UUID,NAME,TYPE", "connection", "show").splitlines():
                uuid, label, kind = (fields(ln) + ["", "", ""])[:3]
                if label in names and label != HOTSPOT and kind in ("802-11-wireless", "wifi") and uuid:
                    self.run("connection", "delete", "uuid", uuid)
            self.last_nudge = -1e9        # (if it was the one it was on: look for another straight away)
            if self.status.state == "connected" and self.status.ssid == ssid:
                self.status.ssid = None
                self._enter("connecting", f"forgot {ssid}")
            return True

    def saved_networks(self) -> dict[str, str]:
        """Network name -> the saved connection for it. A connection isn't always named after its network:
        Raspberry Pi Imager's is "preconfigured", an image's own can be anything. (Asked again only when the
        list of saved connections changes.)"""
        self.network_of()
        return self._ssids[1]

    def network_of(self) -> dict[str, str]:
        """Saved connection -> the network it's for (every connection, two for one network included)."""
        names = tuple(self.saved())
        if names != self._ssids[0]:
            found, each = {}, {}
            for name in names:
                try:
                    ssid = self.run("-g", "802-11-wireless.ssid", "connection", "show", name).strip()
                except RuntimeError:
                    ssid = ""
                each[name] = ssid or name
                found.setdefault(ssid or name, name)
            self._ssids = (names, found, each)
        return self._ssids[2]

    def wake_radio(self) -> None:
        """Once, before the first look: the radio on, whatever left it off."""
        if self._radio_on:
            return
        self._radio_on = True
        self.unblock()
        try:
            self.run("radio", "wifi", "on", timeout=10)
        except RuntimeError as error:
            log.info("couldn't switch Wi-Fi on: %s", error)

    def scan(self, rescan: bool | None = None, mark_saved: bool = True) -> list[Network]:
        """Networks in range, strongest first, one entry per name. ``rescan``: True looks around now; False
        only reads what the radio last saw; None lets NetworkManager decide (it looks if its list is over 30 s
        old). Looking around takes the Pi Zero's one radio off its network for a moment. ``mark_saved`` False
        skips the question "which of them are saved" (one more nmcli run): ``Network.saved`` is then False."""
        args = ["-t", "-f", "ACTIVE,SSID,SIGNAL,SECURITY,DEVICE,FREQ", "device", "wifi", "list"]
        if rescan is not None:
            args += ["--rescan", "yes" if rescan else "no"]
        saved, seen, heard = set(self.saved_networks()) if mark_saved else set(), {}, {}
        for ln in self.run(*args).splitlines():
            active, ssid, signal, security, device, freq = (fields(ln) + [""] * 6)[:6]
            if not ssid:
                continue   # hidden networks are typed in by name on the setup page
            n = Network(ssid, int(signal or 0), security not in ("", "--"), ssid in saved, active == "yes")
            band, per = band_of(freq), heard.setdefault(ssid, {"bands": set(), "devices": {}})
            if band:
                per["bands"].add(band)
            if device:   # each adapter that hears it: on 5 GHz first, then the strongest
                per["devices"][device] = max(per["devices"].get(device, (False, -1)), (band == "5", n.signal))
            # one name can be several radios (2.4 + 5 GHz): the one it's joined to wins, then signal,
            # or a stronger idle radio hides the connection and setup would replace a working network
            if ssid not in seen or (n.active, n.signal) > (seen[ssid].active, seen[ssid].signal):
                seen[ssid] = n
        for ssid, n in seen.items():
            n.bands = tuple(b for b in ("2.4", "5") if b in heard[ssid]["bands"])
            n.devices = tuple(d for d, _ in sorted(heard[ssid]["devices"].items(), key=lambda kv: kv[1], reverse=True))
            n.device = n.devices[0] if n.devices else ""
        return sorted(seen.values(), key=lambda n: (-n.active, -n.signal))

    def link(self) -> tuple[bool, str | None, bool]:
        """(online, Wi-Fi name, wired) from the devices' states."""
        online, ssid, wired = False, None, False
        found = []
        for dev, kind, state in self.devices():
            if kind == "wifi":
                found.append(dev)
                self.wifi = self.wifi or dev
            if state != "connected":
                continue
            if kind == "ethernet":
                online = wired = True
            elif kind == "wifi":
                active = [n for n in self.scan(rescan=False, mark_saved=False) if n.active]   # (every 5 s: never a scan, and only the one it is on is wanted)
                if active and active[0].ssid:
                    online, ssid = True, active[0].ssid
        if found and self.wifi not in found:   # the adapter it first saw was unplugged (a USB one): use one that is here
            self.wifi = found[0]
        return online, ssid, wired

    def bands(self, device: str | None = None) -> tuple:
        """Which bands the Wi-Fi adapter supports (any of them, without ``device``): a Pi Zero (2) W's own chip
        only does 2.4 GHz, a USB adapter may do 5 GHz too (setup page hint)."""
        five = False
        for dev in [device] if device else (self.wifi_devices() or [self.wifi or "wlan0"]):
            try:
                caps = self.run("-t", "-f", "WIFI-PROPERTIES", "device", "show", dev)
            except RuntimeError:
                continue
            five = five or "5GHZ:YES" in caps.upper().replace(" ", "")
        return ("2.4", "5") if five else ("2.4",)

    def wifi_devices(self, strict: bool = False) -> list[str] | None:
        """The Wi-Fi adapters NetworkManager lists. If it doesn't answer: none, or (``strict``) None, which isn't the
        same as none (setup can't open: bongo/setup_screen.py)."""
        try:
            return [dev for dev, kind, _state in self.devices() if kind == "wifi"]
        except RuntimeError:
            return None if strict else []

    def pick_device(self, heard: Network | None) -> str:
        """The Wi-Fi adapter to use for a network: the one chosen in Settings (while it's here), else one that
        hears the network (on 5 GHz first, then the strongest), else the first adapter. A Pi Zero's own radio
        only hears 2.4 GHz, so a 5 GHz network is heard only by a USB adapter: joining with the first adapter
        listed always failed, though the network was in the list."""
        here = self.wifi_devices()
        known = heard.devices if heard else ()   # (a chosen adapter that can't hear this network is no use for it)
        if self.adapter and (self.adapter in here or not here) and (not known or self.adapter in known):
            return self.adapter
        for dev in known:
            if dev in here or not here:
                return dev
        return self.wifi or "wlan0"

    def join_device(self, ssid: str) -> str:
        return self.pick_device(self._heard.get(ssid) or next((n for n in self.nearby if n.ssid == ssid), None))

    def adapters(self) -> list[dict]:
        """The Wi-Fi adapters, for the setup page and Settings: which, what kind, what bands, and whether it's on a
        network. Kept ``ADAPTERS_AGE`` seconds (the setup page asks every few seconds)."""
        now = self.clock()
        if now - self._adapters[0] < ADAPTERS_AGE:
            return self._adapters[1]
        out = [{"device": dev, "kind": adapter_kind(dev), "bands": list(self.bands(dev)), "in_use": state == "connected"}
               for dev, kind, state in self.devices() if kind == "wifi"]
        self._adapters = (now, out)
        return out

    def choose_adapter(self, device: str) -> bool:
        """Settings > Wi-Fi > Join with: this adapter for every network (\"\": let the Matrix choose). False: it
        has no adapter by that name."""
        if device and device not in self.wifi_devices():
            return False
        self.adapter = device
        return True

    # -- the setup hotspot ------------------------------------------------------------------------
    def open_setup(self, why: str, keep_password: bool = False) -> None:
        with self._lock:
            try:
                self.nearby = self.scan(rescan=True)   # the radio can't look around once it's the hotspot
            except RuntimeError:
                pass
            if not (keep_password and self._setup_pw):
                self._setup_pw = self.password()
            ssid, pw = f"Matrix-Setup-{self.suffix.upper()}", self._setup_pw
            self._hotspot(ssid, pw)
            self.status.hotspot = {"ssid": ssid, "password": pw}   # before the state: screens never see setup without it
            self._enter("setup", why)
            self.status.bands = self.bands()
            self.last_check = self.last_used = self.clock()
            self._opened_wall = time.time()
            self.status.offline_left = max(0, int(self.window_until - self.clock())) if self.offline_active() else 0
            log.info("setup opened (%s): join %s", why, ssid)

    def _hotspot(self, ssid: str, pw: str) -> None:
        """Start the setup hotspot from a profile of our own (``HOTSPOT_SECURITY``); if NetworkManager won't
        take that, its own one-line hotspot, as before."""
        dev = self.wifi or "wlan0"
        try:
            try:
                self.run("connection", "delete", HOTSPOT)
            except RuntimeError:
                pass   # none left from last time
            self.run("connection", "add", "type", "wifi", "ifname", dev, "con-name", HOTSPOT, "autoconnect", "no",
                     "ssid", ssid, "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
                     "ipv4.method", "shared", "ipv6.method", "disabled", *HOTSPOT_SECURITY, "wifi-sec.psk", pw)
            self.run("connection", "up", HOTSPOT, timeout=40)
        except RuntimeError as error:
            log.info("setup hotspot: its own profile didn't start (%s); trying NetworkManager's", error)
            self.run("device", "wifi", "hotspot", "ifname", dev, "con-name", HOTSPOT, "ssid", ssid, "password", pw)

    def close_setup(self, why: str) -> None:
        with self._lock:
            try:
                self.run("connection", "down", HOTSPOT)
            except RuntimeError:
                pass   # already down
            try:
                self.run("connection", "delete", HOTSPOT)
            except RuntimeError:
                pass
            self.status.hotspot = None
            self._enter("connecting", why)
            self.last_nudge = -1e9
            log.info("setup closed (%s)", why)

    def used(self) -> None:
        """The setup page was used: keep setup open (``SETUP_IDLE`` counts from now)."""
        self.last_used = self.clock()
        if self.status.state == "setup":
            self._someone_came()

    # -- offline mode ---------------------------------------------------------------------------------
    def offline_active(self) -> bool:
        """On, and allowed: only a Matrix that has joined Wi-Fi once can go offline (a new one must never lock itself out)."""
        return self.offline_mode and self.wifi_once

    def window_open(self) -> bool:
        return self.clock() < self.window_until

    def set_offline(self, mode: bool | None = None, retry: bool | None = None) -> bool:
        """Settings > Wi-Fi: False if offline mode was asked for before it has ever joined Wi-Fi."""
        with self._lock:
            if mode and not self.wifi_once:
                return False
            if mode is not None:
                self.offline_mode = bool(mode)
            if retry is not None:
                self.offline_retry = bool(retry)
            self.status.offline = self.offline_active()
            back = self._radio_off and (not self.offline_active() or self.offline_retry)
        if back:   # (it was switched off for "no Wi-Fi attempts": back on for the other choices)
            self._radio("on")
        return True

    def _radio(self, state: str) -> None:
        try:
            self.run("radio", "wifi", state, timeout=10)
            self._radio_off = state == "off"
        except RuntimeError as error:
            log.info("couldn't switch Wi-Fi %s: %s", state, error)

    def hotspot_clients(self) -> bool:
        """Whether a phone or PC has joined the setup hotspot since it opened (it was given an address)."""
        try:
            return any(os.path.getsize(f) > 0 and os.path.getmtime(f) >= self._opened_wall for f in glob.glob(self.leases))
        except OSError:
            return False

    def _someone_came(self) -> None:
        """A phone or PC came to the setup hotspot while offline mode was on: they mean to connect the Matrix, so
        offline mode goes off (and stays off) and the panel says so."""
        with self._lock:
            if not self.offline_active():
                return
            self.offline_mode = self.status.offline = False
            self.status.offline_left = 0
            self.status.notice = ("OFFLINE OFF", "Someone joined", "setup")
            self.status.notice_until = self.clock() + NOTICE
            log.info("someone joined setup: offline mode is off")
        if self.on_offline_off:
            try:
                self.on_offline_off()
            except Exception as error:   # (saving it is best effort: it's off in memory either way)
                log.warning("couldn't save offline mode off: %s", error)

    def _silence(self) -> None:
        """The setup window is over in offline mode: close setup, say so once, and stay quiet."""
        self.close_setup("offline mode: the setup window is over")
        self._enter("offline", "offline mode")
        self.status.offline, self.status.offline_left = True, 0
        self.status.notice = ("SETUP CLOSED", "Offline mode", "Reboot: reopen")
        self.status.notice_until = self.clock() + NOTICE
        if not self.offline_retry:   # no Wi-Fi attempts at all: NetworkManager's own reconnecting too
            self._radio("off")

    def reopen(self) -> bool:
        """Settings > Wi-Fi > Reopen setup: leave the network and open setup now (not mid-join)."""
        with self._lock:
            if self.status.state in ("setup", "joining"):
                return self.status.state == "setup"
            if self.offline_active():
                self.window_until = self.clock() + OFFLINE_WINDOW   # setup asked for by hand: it keeps its 5 minutes
            self._radio("on")   # (offline mode without reconnecting leaves it off)
            self.open_setup("asked for in Settings")
            return True

    def rescan(self) -> bool:
        """The setup page's Rescan: the hotspot goes off for a few seconds while the radio looks
        around, then comes back with the same name and password (phones rejoin by themselves)."""
        with self._lock:
            if self.status.state != "setup" or self.status.scanning:
                return False
            self.status.scanning = True
        threading.Thread(target=self._rescan, daemon=True, name="wifi-rescan").start()
        return True

    def _rescan(self) -> None:
        try:
            time.sleep(self.settle)            # the page's answer reaches the phone first
            with self._lock:
                if self.status.state != "setup":
                    return
                try:
                    self.run("connection", "down", HOTSPOT)
                except RuntimeError:
                    pass
            time.sleep(self.settle)            # the radio settles before it looks, so the list is new
            with self._lock:
                if self.status.state != "setup":   # a saved network came back meanwhile: stay on it
                    return
                self.open_setup("looked around again", keep_password=True)
        except RuntimeError as error:
            log.warning("rescan failed: %s", error)
        finally:
            self.status.scanning = False

    def join(self, ssid: str, password: str = "", hidden: bool = False, country: str = "") -> bool:
        """From the setup page: leave setup and try ``ssid``; keep it only if it works (on a thread,
        so the page gets its answer before the hotspot goes). Only while setup is open, one at a time."""
        with self._lock:
            if self.status.state != "setup" or self.status.scanning:
                return False
            self.status.error, self.status.joining = "", ssid
            self._enter("joining", f"trying {ssid}")
            self._join_id += 1
            ident = self._join_id
        threading.Thread(target=self._join, args=(ssid, password, hidden, country, ident), daemon=True, name="wifi-join").start()
        return True

    def _current(self, ident: int | None) -> bool:
        return self.status.state == "joining" and (ident is None or ident == self._join_id)

    def _join(self, ssid: str, password: str, hidden: bool, country: str = "", ident: int | None = None) -> bool:
        # no lock while NetworkManager tries (up to a minute): tick() leaves "joining" alone
        try:
            before = self.wifi_uuids()   # whatever was saved before this try stays saved, whatever its name
        except RuntimeError:
            before = None
        time.sleep(self.settle)   # let the page's answer reach the phone before the hotspot goes
        with self._lock:
            try:
                self.run("connection", "down", HOTSPOT)
            except RuntimeError:
                pass
            self.status.hotspot = None
        if country:
            self.country(country)
        args = ["--wait", str(JOIN_WAIT), "device", "wifi", "connect", ssid] + \
            (["password", password] if password else []) + ["ifname", self.join_device(ssid)]
        try:   # a saved network with no password typed: its own saved connection, with the password it keeps
            mine = self.saved_networks().get(ssid) if not password else None
        except RuntimeError:
            mine = None
        try:
            if mine:
                if not hidden:                             # (a hidden one never shows in a list: no use waiting)
                    self._wait_until_seen(ssid, ident)
                dev = self.join_device(ssid)   # (named only when it isn't the first adapter: NetworkManager picks well alone)
                self.run("--wait", str(JOIN_WAIT), "connection", "up", mine, *(("ifname", dev) if dev != (self.wifi or "wlan0") else ()),
                         timeout=JOIN_WAIT + 15)
            elif hidden:   # never in a scan, so nmcli can't tell its security: a profile that says so
                self._join_by_profile(ssid, password, hidden=True)
            else:
                self._wait_until_seen(ssid, ident)
                args[-1] = self.join_device(ssid)   # (heard by now: the adapter that hears it)
                try:
                    self.run(*args, timeout=JOIN_WAIT + 15)
                except RuntimeError as error:
                    low = str(error).lower()
                    if not ("no network with ssid" in low or "key-mgmt" in low) or not self._current(ident):
                        raise
                    # the list wasn't back yet (the radio was the hotspot a moment ago): once more, spelled out
                    log.info("couldn't join %s at first (%s): trying once more", ssid, error)
                    self._forget_new(before)
                    time.sleep(self.settle)
                    self._join_by_profile(ssid, password, hidden=False)
        except RuntimeError as error:
            log.info("couldn't join %s: %s", ssid, error)
            if mine and plain_reason(str(error)) == "the password wasn't accepted":
                with self._lock:
                    if self._current(ident):
                        self.status.retype = ssid      # the setup page asks for the password this time
                if not self._landed(ssid, ident):
                    self._failed(ssid, f"Couldn't join {ssid}: its saved password wasn't accepted. Type its password.", ident)
                    return False
            if self._landed(ssid, ident):   # NetworkManager gave up waiting, but the join finished anyway (slow DHCP)
                log.info("…but it's on %s after all", ssid)
                return self._joined(ssid, ident)
            with self._lock:
                current = self._current(ident)
            if current:   # only a network that works is kept (never one a newer try just saved)
                self._forget_new(before)
            with self._lock:
                if self._current(ident) and password and plain_reason(str(error)) == "the password wasn't accepted":
                    try:   # a network saved before this try: its password may have just been changed, so ask next time
                        if ssid in self.saved_networks():
                            self.status.retype = ssid
                    except RuntimeError:
                        pass
            self._failed(ssid, f"Couldn't join {ssid}: {plain_reason(str(error))}.", ident)
            return False
        return self._joined(ssid, ident)

    def _forget_new(self, before: set | None) -> None:
        """Delete the profiles a try made (whatever saved before it stays, whatever its name)."""
        if before is None:
            return
        try:
            for uuid in self.wifi_uuids() - before:   # even if it's "Name 1"
                self.run("connection", "delete", "uuid", uuid)
        except RuntimeError:
            pass

    def _wait_until_seen(self, ssid: str, ident: int | None = None) -> bool:
        """Look around until ``ssid`` is in the list (up to ``SEEN_WAIT``): straight after the hotspot goes the
        radio needs a few seconds, and joining before then fails as if the network weren't there."""
        end = self.clock() + SEEN_WAIT
        while True:
            try:
                found = next((n for n in self.scan(rescan=True) if n.ssid == ssid), None)
                if found:
                    self._heard[ssid] = found   # which adapter hears it: the join uses that one
                    return True
            except RuntimeError:
                pass   # "scanning not allowed" just now: look again in a moment
            if self.clock() >= end or not self._current(ident):
                return False
            time.sleep(max(self.settle, 0.01))
            if self.settle <= 0:   # (the tests' clock doesn't move by itself)
                return False

    def _join_by_profile(self, ssid: str, password: str, hidden: bool) -> None:
        """Join from a profile that names the security itself (a hidden network, or one the list doesn't show)."""
        self.run("connection", "add", "type", "wifi", "ifname", self.join_device(ssid), "con-name", ssid, "ssid", ssid,
                 *(("802-11-wireless.hidden", "yes") if hidden else ()),
                 *(("wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password) if password else ()))
        self.run("--wait", str(JOIN_WAIT), "connection", "up", ssid, timeout=JOIN_WAIT + 15)

    def _landed(self, ssid: str, ident: int | None = None, looks: int = 5) -> bool:
        """Whether it's on ``ssid`` after all, looking a few times (``settle`` s apart) as an address arrives."""
        for k in range(looks):
            with self._lock:
                if not self._current(ident):   # given up on meanwhile: nothing to wait for
                    return False
            try:
                online, now, _wired = self.link()
            except RuntimeError:
                online, now = False, None
            if online and now == ssid:
                return True
            if k < looks - 1:
                time.sleep(self.settle)
        return False

    def _joined(self, ssid: str, ident: int | None) -> bool:
        with self._lock:
            if not self._current(ident):   # given up on meanwhile (the watchdog), maybe a newer try: leave it be
                return False
            self.status.joining = self.status.retype = None
            self._enter("connected", f"on {ssid}")
            self.status.ssid, self._setup_pw = ssid, None
        log.info("joined %s from the setup page", ssid)
        return True

    def _failed(self, ssid: str, why: str, ident: int | None = None) -> None:
        with self._lock:
            if not self._current(ident):
                return
            self.status.error = why                       # first, so the screens never show setup without it
            try:
                self.open_setup(f"couldn't join {ssid}", keep_password=True)
            except RuntimeError as error:
                log.warning("couldn't reopen setup: %s", error)
                self._enter("connecting", "setup wouldn't reopen")
            self.status.joining = None

    # -- when setup can't open (the panel says so: bongo/setup_screen.py) -------------------------------------
    def _setup_possible(self, now: float) -> bool:
        """False while setup can't open: no Wi-Fi adapter is listed (looked at every tick, so one plugged in is used
        straight away), or the next try after a failed start isn't due."""
        if self._empty:
            here = self.wifi_devices(strict=True)
            if here is None:
                return False                  # NetworkManager didn't answer: no change, nothing said again
            if not here:
                self._no_adapter(now)
                return False
            if self._said == "no_adapter":
                log.info("a Wi-Fi adapter is here now (%s)", ", ".join(here))
                self._said, self.status.problem = "", ""
            self._empty = []
            if self.saved():                  # a saved network may be in range now: one go at it before setup takes the radio
                self.nudge()
                self._next_try = now + NUDGE
                return False
        return now >= self._next_try

    def _no_adapter(self, now: float) -> None:
        """No Wi-Fi adapter listed. Said (panel and log) only once it has been so for ``NO_ADAPTER_LOOKS`` looks."""
        if len(self._empty) < NO_ADAPTER_LOOKS and (not self._empty or now - self._empty[-1] >= NO_ADAPTER_APART):
            self._empty.append(now)
        if len(self._empty) < NO_ADAPTER_LOOKS:
            return
        st = self.status
        if self._said != "no_adapter":
            st.onboard = onboard_wifi()
            log.warning("no Wi-Fi adapter found, so setup Wi-Fi can't open: %s", "the board's own Wi-Fi isn't there "
                        "(restart the Matrix)" if st.onboard else "plug in a Wi-Fi adapter")
            self._said = "no_adapter"
        self._problem("no_adapter")

    def _setup_failed(self, error, now: float) -> None:
        """Setup Wi-Fi didn't start: as there is no Wi-Fi adapter at all, or (one is there) it wouldn't. The first time
        it is tried again in ``FIRST_RETRY`` s with nothing said; from the second failure in a row the panel says so
        and counts down ``SETUP_RETRY`` s to each next try."""
        here = self.wifi_devices(strict=True)
        if here == []:
            self._no_adapter(now)
            return
        if here is None:                      # (NetworkManager didn't answer: no change; a try again soon)
            self._next_try = now + FIRST_RETRY
            return
        self._empty = []
        self._fails += 1
        if self._fails == 1:
            self._next_try = now + FIRST_RETRY
            log.info("setup Wi-Fi didn't start (%s): trying again in %d s", error, FIRST_RETRY)
            return
        self._next_try = self.status.retry_at = now + SETUP_RETRY
        if self._said != "setup_failed":   # (said once, offline mode or not)
            log.warning("setup Wi-Fi wouldn't start (%s): trying again every %d s. If it keeps failing, this Wi-Fi "
                        "adapter may not be able to host setup Wi-Fi: try another adapter", error, SETUP_RETRY)
            self._said = "setup_failed"
        else:
            log.info("setup Wi-Fi still wouldn't start (%s)", error)
        self._problem("setup_failed")

    def _problem(self, kind: str) -> None:
        """Note why setup can't open, for the panel: never in offline mode (it isn't meant to be online)."""
        self.status.problem = "" if self.offline_active() else kind

    # -- the state machine --------------------------------------------------------------------
    def _enter(self, state: str, note: str) -> None:
        if state in ("connected", "setup"):   # the panel's message holds until now
            if self._said:
                log.info("setup Wi-Fi problem over: %s", "online" if state == "connected" else "setup Wi-Fi is open")
            self.status.problem, self.status.retry_at, self._said = "", 0.0, ""
            self._fails, self._empty, self._next_try = 0, [], 0.0
        if state == "connected":
            self.status.error = ""   # on a network now: an earlier "couldn't join" no longer applies
        if self.status.state != state:
            self.status.state, self.status.since = state, self.clock()
        self.status.note = note

    def nudge(self) -> None:
        """Ask NetworkManager to bring up the strongest saved network in range (it may be waiting)."""
        self.last_nudge = self.clock()
        try:
            nearby = self.scan(rescan=True)
        except RuntimeError as error:   # "scanning not allowed" straight after another look: next time
            log.info("couldn't look for networks: %s", error)
            return
        names = self.saved_networks()
        for n in nearby:
            if n.saved:   # (one whose saved password was refused too: the refusal may have been a weak signal)
                dev = self.pick_device(n)
                try:
                    self.run("connection", "up", names.get(n.ssid, n.ssid), *(("ifname", dev) if dev != (self.wifi or "wlan0") else ()),
                             timeout=40)
                    return
                except RuntimeError as error:
                    log.info("couldn't join %s: %s", n.ssid, error)

    def tick(self) -> str:
        with self._lock:
            self.wake_radio()
            now, st = self.clock(), self.status
            if st.state == "joining":
                if now - st.since > JOIN_LIMIT:   # NetworkManager never answered: don't leave it offline
                    self._failed(st.joining or "the network", f"Couldn't join {st.joining}: the network didn't answer in time.")
                return self.status.state
            if st.state == "setup":
                if self.offline_active():
                    if self.hotspot_clients():
                        self._someone_came()
                    elif not self.window_open():
                        self._silence()
                        return self.status.state
                    else:
                        st.offline_left = max(0, int(self.window_until - now))
                if now - self.last_used >= SETUP_IDLE and not (self.offline_active() and self.window_open()):
                    self.close_setup("nobody used setup for 15 minutes")
                elif now - self.last_check >= RECHECK:
                    self.last_check = now
                    try:
                        self.nearby = self.scan(rescan=True) or self.nearby
                        back = [n for n in self.nearby if n.saved and n.ssid != st.retype]   # (not one whose saved password was refused: setup stays open to type it)
                    except RuntimeError:
                        back = []
                    if back:
                        self.close_setup(f"{back[0].ssid} is back in range")
                return self.status.state
            online, ssid, wired = self.link()
            st.ssid, st.wired = ssid, wired
            if online and ssid is not None and ssid == st.retype:
                st.retype = None                           # on it after all (the router's password put back, say)
            if online:
                if ssid and not self.wifi_once:
                    self.wifi_once = True
                    if self.on_wifi:
                        try:
                            self.on_wifi()
                        except Exception as error:   # (not saved: not kept, so the next tick tries again)
                            self.wifi_once = False
                            log.warning("couldn't save that it has joined Wi-Fi: %s", error)
                self._enter("connected", "on a cable" if wired else f"on {ssid}")
                st.offline = self.offline_active()
                return st.state
            offline = self.offline_active()
            st.offline = offline
            if offline and not self.window_open():   # silenced: no setup, no connect screen
                if st.state != "offline":
                    self._enter("offline", "offline mode")
                if not self.offline_retry and not self._radio_off:
                    self._radio("off")   # (it was online when the window ended: no attempts either)
                if self.offline_retry and now - self.last_nudge >= NUDGE and self.saved():
                    self.nudge()   # (internet that drops out comes back by itself)
                return st.state
            if st.state in ("starting", "connected", "offline"):
                self._enter("connecting", "looking for a saved network")
            wait = SETUP_AFTER if self.settled() else SETUP_AFTER_NEW
            if offline:
                wait = min(wait, OFFLINE_OPEN_AFTER)
            if not self.saved() or now - st.since >= wait:
                if not self._setup_possible(now):
                    if not self._empty and self.saved() and now - self.last_nudge >= NUDGE:
                        self.nudge()   # (waiting to try setup again: a saved network coming back is still joined)
                    return st.state
                if self._fails:
                    self.unblock()     # (a radio blocked since start-up lists as an adapter, and fails every try)
                try:
                    self.open_setup("no saved network yet" if not self.saved() else
                                    "no saved network for 5 minutes" if wait == SETUP_AFTER else "its saved network isn't here")
                except RuntimeError as error:
                    self._setup_failed(error, now)
            elif now - self.last_nudge >= NUDGE:
                self.nudge()
            return self.status.state

    def run_forever(self, stop: threading.Event) -> None:
        failed, said = 0, None
        while not stop.is_set():
            try:
                self.tick()
                failed, said = 0, None
            except Exception as error:   # NetworkManager hiccups must never stop the player
                failed += 1
                if str(error) != said:   # said once, not every few seconds for as long as it lasts
                    said = str(error)
                    log.warning("network check failed (it keeps trying): %s", error, exc_info=not isinstance(error, RuntimeError))
            stop.wait(min(TICK * 2 ** min(failed, 4), 60) if failed else TICK)   # 10, 20, 40, 60 s between failed tries


def available() -> bool:
    """Only on a machine where NetworkManager is in charge and we may drive it (the Pi, as root)."""
    from bongo.netname import can_manage_system
    if not (can_manage_system() and shutil.which("nmcli")):
        return False
    for wait in (0, 2, 4, 8):   # on a slow first boot NetworkManager may still be starting: asked a few times
        time.sleep(wait)
        try:
            if "running" in nmcli("-t", "-f", "RUNNING", "general", timeout=10):
                return True
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass
    log.warning("NetworkManager isn't running here: Wi-Fi setup is off until the display restarts")
    return False
