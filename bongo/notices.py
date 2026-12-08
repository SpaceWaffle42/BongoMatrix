"""Every word the Matrix says about itself, rather than a screen of a module's: one table (council 8 Dec 2026).

``PANEL``: the panel's words, as lines of (text, colour). ``DASHBOARD``: what the dashboard and the hub are told.
(The Now page's own button and note words are in bongo/web/static/js/timeset.js, as page text lives in the page.)
"""
from __future__ import annotations

from bongo import netname

BLUE, WHITE, RED = netname.NAME_COLOUR, (236, 238, 241), (255, 138, 146)

PANEL = {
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
