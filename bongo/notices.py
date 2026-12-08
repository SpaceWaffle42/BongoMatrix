"""Every word the Matrix says about itself, rather than a screen of a module's: one table (council 8 Dec 2026).

``PANEL_LINES``: the panel's words, as lines of (text, colour). ``DASHBOARD``: what the dashboard and the hub are told.
(The Now page's own button and note words are in bongo/web/static/js/timeset.js, as page text lives in the page.)

The resilience features (safe start, bongo/crashloop.py; the power and heat warnings, bongo/health.py) have theirs
below: ``PANEL`` (their 10 s Text-screen lines), the dashboard notes (``dashboard``, through ``/api/state``
``notices``, so the pages hold no words of their own for these), ``HUB_SAFE`` and the log lines (``LOG``). Plain
words for owners: no "crash", no "voltage", nothing that sounds like the owner did something wrong.
"""
from __future__ import annotations

from bongo import netname

BLUE, WHITE, RED = netname.NAME_COLOUR, (236, 238, 241), (255, 138, 146)

PANEL_LINES = {
    # setup Wi-Fi can't open (bongo/setup_screen.py): two views each, taking turns ("{left}": m:ss to the next try)
    "no_adapter": [[("NO WI-FI", RED), ("ADAPTER", RED)], [("Plug in a", BLUE), ("Wi-Fi adapter", WHITE)]],
    "no_adapter_onboard": [[("NO WI-FI", RED), ("ADAPTER", RED)], [("Restart the", BLUE), ("Matrix", WHITE)]],
    "setup_failed": [[("CAN'T OPEN", RED), ("SETUP WI-FI", WHITE)], [("TRYING AGAIN", BLUE), ("in {left}", WHITE)]],
    "setup_retrying": [("TRYING AGAIN", BLUE), ("now...", WHITE)],   # (the countdown at 0: the try is under way)
    # the Matrix's clock isn't set (bongo/notset.py): one line at a time, under --:--
    "time_not_set": [("TIME NOT SET", WHITE), ("SET ON PHONE", BLUE)],
}

DASHBOARD = {
    "clock_synced": "The Matrix already has the time from the internet.",
    "clock_cant_tell": "This Matrix can't tell whether its clock is set, so it won't take a phone's time.",
    "clock_bad": "That time doesn't look right: check the phone's own date and time.",
    "clock_not_allowed": "This Matrix can't set its clock (it isn't running as root).",
    "hub_dimmed": "Time not set: dimmed until the clock is set",
}


# -- the panel (a 10 s Text screen; one shared switch, Settings > Device, ``panel_status``) --------------------------------
PANEL = {
    "safe": "Safe start",
    "power": "Power too weak",
    "hot": "Running hot",
    "back": "Back after a power cut",       # Settings > Device, "Say when it comes back after losing power"
    "back_narrow": "Back after power cut",  # ...on a panel too narrow for "a power cut" in the lines' face
}
BACK_WIDE = 66   # columns "a power cut" takes in the status lines' face (6x13): narrower panels drop the "a"


def power_cut(width: int) -> str:
    """The power-cut line for a panel (its safe area) ``width`` columns wide: on two lines in the same face as the
    others, "Back after" / "a power cut" where it fits, else "Back after" / "power cut"."""
    return PANEL["back"] if width >= BACK_WIDE else PANEL["back_narrow"]

# -- the dashboard -----------------------------------------------------------------------------------------------------
SAFE_NOTE = ("The Matrix had trouble starting with your settings, so it started with the default settings instead. "
             "Your settings are kept as they were: put them right, then press Use my settings again.")
SAFE_ACTION = "Use my settings again"
SAFE_ACTION_DONE = "Trying your settings again"
SAFE_ACTION_FAILED = "Couldn't try your settings again"
SAFE_NOT_ON = "It isn't on a safe start"
SAFE_CANT_LEAVE = "Couldn't end the safe start: the SD card may be full or read-only"
POWER_NOTE = ("The power supply is too weak: the Matrix may flicker or restart. "
              "Use a stronger power supply (the one made for the Pi) and a short, good cable.")
HOT_NOTE = "Running hot{degrees}: the Pi slows down to cool off. Give it some air, out of the sun and away from heaters."
EARLIER_NOTE = ("The power supply was too weak at some point since the Pi started. "
                "If the Matrix flickers or restarts, try a stronger one.")
SWITCH_LABEL = "Show warnings on the panel"
SWITCH_HELP = ('Shows "Safe start", "Power too weak" or "Running hot" on the panel for 10 seconds when one applies '
               "(power and heat after 5 minutes, then once an hour; never in the sleep hours). The dashboard and Logs say it either way.")

# -- the hub (matrix.local): a short warning under this Matrix's card ---------------------------------------------------
HUB_SAFE = "Safe start: using default settings"

# -- the log (warnings and errors are kept on the card: Logs > Download logs) ---------------------------------------------
LOG = {
    "safe": "Safe start: the display had trouble starting {failed} times in the last {minutes} minutes, so it started "
            "with the default settings; your settings are kept as they were in {file}",
    "safe_again": "Safe start: still using the default settings (your settings haven't changed since)",
    "safe_left_saved": "Safe start ended: the settings were changed, so they are being tried again",
    "safe_left_asked": "Safe start ended: Use my settings again was pressed",
    "safe_left_reboot": "Safe start ended: the Pi was restarted, so your settings get another try",
    "safe_left_update": "Safe start ended: a new version was installed, so your settings get another try",
    "restart_for_settings": "trying the saved settings again",
    "not_noted": "couldn't note this start (the SD card may be full or read-only), so a display that keeps failing "
                 "to start can't be caught: {error}",
    "not_cleared": "couldn't clear the start count (the SD card may be full or read-only): {error}",
    "not_checked": "couldn't check the start count",
    "power": "The power supply is too weak: the Matrix may flicker or restart",
    "power_ok": "The power supply is fine again",
    "power_ok_since": "The power supply has been fine for 10 minutes (it was too weak earlier since the Pi started)",
    "earlier": "The power supply was too weak earlier, since the Pi started",
    "hot": "Running hot ({celsius:.0f} °C): the Pi slows down to cool off; give it some air",
    "hot_plain": "Running hot: the Pi slows down to cool off; give it some air",
    "hot_ok": "No longer running hot",
    "soft": "The Pi is holding its processor back a little for heat ({celsius} °C)",
    "soft_ok": "The Pi is no longer holding its processor back for heat",
    "journal_capped": "capped the system journal at 48 MB on the card (from the next start of the Pi)",
    "journal_not_capped": "couldn't cap the system journal: {error}",
    "status_failed": "power and heat status failed",
    "line_failed": "power and heat panel line failed",
    "trial_ended": "Safe start: the panel settings being tried were set aside (they are tried again after safe start)",
}


def hot_note(celsius) -> str:
    return HOT_NOTE.format(degrees=f" ({round(celsius)} °C)" if isinstance(celsius, (int, float)) else "")


def dashboard(safe: dict | None, health: dict | None) -> list[dict]:
    """The notes for the dashboard, most important first: [{"kind", "text", "where": [...], "action"?}].
    ``where``: the pages that show it ("now", "settings", "logs")."""
    out = []
    if safe:
        out.append({"kind": "safe", "text": SAFE_NOTE, "action": SAFE_ACTION, "done": SAFE_ACTION_DONE,
                    "failed": SAFE_ACTION_FAILED, "where": ["now", "settings", "logs"]})
    if health:
        if health.get("power"):
            out.append({"kind": "power", "text": POWER_NOTE, "where": ["now", "settings", "logs"]})
        if health.get("hot"):
            out.append({"kind": "hot", "text": hot_note(health.get("celsius")), "where": ["now", "settings", "logs"]})
        if health.get("earlier") and not health.get("power"):
            out.append({"kind": "earlier", "text": EARLIER_NOTE, "where": ["logs"]})
    return out


def hub(safe: dict | None) -> list[str]:
    """The hub card's warning for a safe start (bongo/web: /api/public). Power and heat stay on this Matrix's own pages."""
    return [HUB_SAFE] if safe else []
