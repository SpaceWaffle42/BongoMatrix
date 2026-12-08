"""Playlists by time of day on the dashboard (bongo/playlists.py): what is on now, and "Play Evening now".

    GET  /api/playlists/now                  the switches, the playlist chosen now (and why), when that next changes,
                                             and "Play ... now" if one is on
    POST /api/playlists/play-now {playlist}  play that playlist until the next scheduled change ({playlist: null}: back
                                             to the schedule). Saved in the config (``play_now``), so it survives a
                                             restart; the sleep hours still come first.

The switches, the playlists' days and hours and each screen's days and ticks are saved like the rest of the config
(PUT /api/config; bongo/playlists.py checks them).
"""
from __future__ import annotations

import datetime as dt
import logging
import threading

from flask import jsonify, request

from bongo import config as cfg, playlists
from bongo.playlists import Plan

log = logging.getLogger("bongo.web")


def now_info(config: dict, live) -> dict:
    """What the Playlist and Now pages say about the playlists, at the Matrix's own time."""
    now = cfg.context_factory(config)().now()
    plan = Plan.from_config(config)
    hand = plan.by_hand(now)
    change = plan.next_change(now)
    playing = getattr(live, "playlist", None)   # what the player chose at its last turn (it knows what can play now)
    out = {
        "on": plan.on, "days": plan.days_on, "keep": plan.keep,
        "names": plan.names,
        "scheduled": plan.scheduled(now),
        "wanted": plan.wanted(now),
        "playing": playing,
        "play_now": {"playlist": hand, "until": plan.play_now[1].isoformat(),
                     "until_clock": _clock(plan.play_now[1], now)} if hand else None,
        "next_change": None,
    }
    if change is not None:
        out["next_change"] = {"at": change.isoformat(), "clock": _clock(change, now), "playlist": plan.scheduled(change),
                              "day": playlists.DAYS[change.weekday()] if change.date() != now.date() else None}
    out["sleep_first"] = _sleep_first(config, now, change)
    return out


def _sleep_first(config: dict, now: dt.datetime, change: dt.datetime | None) -> dict | None:
    """The sleep hours starting before (or as) the playlist changes, so the Now page says "then Sleep" (None: they don't,
    or it's them now)."""
    try:
        from bongo.schedule import Schedule
        rule = Schedule.from_config(config)
        if not (rule.sleeps and rule.sleep_from and rule.sleep_to) or rule.asleep(now):
            return None
        left = rule.seconds_until_change(now)
        if left is None:   # (the clock isn't set: no sleep hours to come until it is)
            return None
        nap = now + dt.timedelta(seconds=left)
        if change is not None and nap > change:
            return None
        return {"at": nap.isoformat(), "clock": rule.sleep_from,
                "day": playlists.DAYS[nap.weekday()] if nap.date() != now.date() else None}
    except Exception:   # (only words on a page: never a reason for it to fail)
        log.exception("couldn't tell when the sleep hours start")
        return None


def _clock(when: dt.datetime, now: dt.datetime) -> str:
    """"17:00" by the Matrix's own clock."""
    if when.tzinfo is not None and now.tzinfo is not None:
        when = when.astimezone(now.tzinfo)
    elif when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    return when.strftime("%H:%M")


def register(app, *, live, load, config_path, save_lock=None) -> None:
    """``save_lock``: the dashboard's own (PUT /api/config holds it), so a save at the same moment can't lose this one."""
    lock = save_lock or threading.Lock()

    @app.get("/api/playlists/now")
    def playlists_now():
        return jsonify(now_info(load(), live))

    @app.post("/api/playlists/play-now")
    def playlists_play_now():
        sent = request.get_json(silent=True)
        if not isinstance(sent, dict) or "playlist" not in sent:
            return jsonify(error='send {"playlist": a playlist id, or null}'), 400
        wanted = sent["playlist"]
        if wanted is not None and not isinstance(wanted, str):
            return jsonify(error='send {"playlist": a playlist id, or null}'), 400
        with lock:
            config = load()
            plan = Plan.from_config(config)
            if wanted is None:
                config.pop("play_now", None)
            else:
                if not plan.on:
                    return jsonify(error="Switch on Playlists by time of day first (Settings › Schedules)."), 409
                if wanted not in plan.ids:
                    return jsonify(error="There's no such playlist."), 404
                now = cfg.context_factory(config)().now()
                until = plan.next_change(now)
                if until is not None and until.tzinfo is None:
                    until = until.astimezone()   # no time zone set: the Pi's own, by its rules on that day (summer time too)
                if until is None:
                    return jsonify(error="Nothing is scheduled to change, so there's nothing to play early."), 409
                if plan.scheduled(now) == wanted:
                    config.pop("play_now", None)   # it's on already: nothing to hold
                else:
                    config["play_now"] = {"playlist": wanted, "until": until.isoformat(timespec="seconds")}
            cfg.save(config, config_path)
        log.info("play now: %s", wanted or "back to the schedule")
        live.apply_config()   # the player starts again with it: the panel changes at once
        return jsonify(now_info(load(), live))
