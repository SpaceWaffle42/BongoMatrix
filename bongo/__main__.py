"""Command line.

    python -m bongo list                                  modules and their styles
    python -m bongo preview clock --style lava_metro      write an LED-look GIF
    python -m bongo calibrate --margins 1,2,1,2           show the safe-area test card on the panel
    python -m bongo run                                   drive the panel from data/config.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
import time
from pathlib import Path


def rescue(error: Exception, argv: list[str] | None = None) -> int:
    """This version can't even be loaded: the power went while an update was going in (new code, and a library
    it needs not yet installed). Nothing here uses anything but Python's own library and bongo/update.py, which
    does the same, so it still runs: the display asks the updater to finish the job or put the old version
    back, and the updater does it. Without this the display restarted for ever with a dark panel."""
    from pathlib import Path

    from bongo import update

    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.error("this version can't start: %s: %s", type(error).__name__, error)
    if argv[:1] == ["update"] and "--apply" in argv:
        path = Path(argv[argv.index("--config") + 1]) if "--config" in argv[:-1] else update.DATA / "config.json"
        try:
            config = json.loads(path.read_text())
        except (OSError, ValueError):
            config = {}
        result = update.apply(config if isinstance(config, dict) else {})
        print(result["message"])
        return 0 if result["state"] in ("updated", "up_to_date") else 1
    if argv[:1] == ["run"]:
        try:
            if update.resume():
                logging.warning("an update was cut short (a power cut?): asked the updater to finish it, or put the old version back")
        except Exception as problem:  # noqa: BLE001
            logging.warning("couldn't check for an unfinished update: %s", problem)
    return 1


try:
    from bongo import config as cfg
    from bongo import crashloop
    from bongo.fade import Fader
    from bongo.notices import PANEL, power_cut
    from bongo.module import Context
    from bongo.panel import RecordingPanel
    from bongo.registry import discover
    from bongo.safe_area import SafeArea
    from bongo.schedule import Schedule
except Exception as error:  # noqa: BLE001 - whatever stops it loading
    if __name__ != "__main__":
        raise
    sys.exit(rescue(error))


def _setting(text: str):
    key, _, value = text.partition("=")
    try:
        return key, json.loads(value)
    except json.JSONDecodeError:
        return key, value


def _reading(text: str) -> tuple[str, float]:
    """'temperature=19.5': what ``ctx.reading`` gives a preview (hardware, the known kinds)."""
    from bongo.hardware.rules import UNITS
    kind, _, value = text.partition("=")
    if kind not in UNITS:
        raise argparse.ArgumentTypeError(f"{kind!r} isn't a kind of reading ({', '.join(UNITS)})")
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} isn't a number") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise argparse.ArgumentTypeError(f"{value!r} isn't a number")
    return kind, number


def _margins(text: str) -> dict:
    """'2' or '1,2' or '1,2,1,2' (CSS order: top, right, bottom, left)."""
    values = [int(v) for v in text.split(",")]
    if len(values) not in (1, 2, 4):
        raise ValueError("give 1, 2 or 4 numbers")
    top, right, bottom, left = {1: values * 4, 2: values * 2, 4: values}[len(values)]
    return dict(top=top, right=right, bottom=bottom, left=left)


BIND_TRIES, BIND_WAIT = 5, 2.0   # the dashboard's port: tries, and seconds between them


def _bind(host: str, port: int, app, make, sleep=time.sleep):
    """The dashboard's server, bound to its port. A port that is busy for a moment (the last run's socket still closing after
    a restart) is tried again; still busy after ``BIND_TRIES``, the failure ends the start-up as it always did: the display
    needs its dashboard (the updater's health check asks it), and systemd starts the display again."""
    for attempt in range(1, BIND_TRIES + 1):
        try:
            return make(host, port, app, threaded=True)
        except (OSError, SystemExit) as error:   # (Werkzeug's make_server ends a failed bind with sys.exit(1), not OSError)
            if attempt == BIND_TRIES:
                raise
            logging.warning("the dashboard's port %s is busy (%s); trying again in %g s", port, error, BIND_WAIT)
            sleep(BIND_WAIT)


def _start_dashboard(config, modules, live, config_path) -> None:
    """Serve the dashboard on a background thread; the player keeps the main thread."""
    import threading

    from werkzeug.serving import make_server

    from bongo.pairing import Pairing
    from bongo.web import LogBuffer, create_app

    logs = LogBuffer()
    logging.getLogger().addHandler(logs)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)   # not a line per request: they would fill the Logs page in a minute
    from bongo import __version__, hub as hubs, net, netname, setup_screen

    network = None
    if net.available():   # the Pi with NetworkManager: keep to the saved Wi-Fi, open setup as a last resort
        if config.get("wifi_country"):          # chosen on the setup page: keep it set
            net.apply_country(config["wifi_country"])
        elif not net.current_country():         # none at all (not even from Raspberry Pi Imager): Wi-Fi stays off without one
            net.apply_country("GB")
        def settled() -> bool:   # a browser has paired: it has been set up, so a lost network gets the full 5 minutes
            try:
                return bool(json.loads((config_path.parent / "paired-devices.json").read_text()))
            except (OSError, ValueError):
                return False
        network = net.Manager(netname.mac_suffix(), settled=settled)
        network.adapter = config.get("wifi_adapter", "")   # Settings > Wi-Fi > Join with ("": the one that hears the network)
        network.wifi_once = config.get("wifi_once") is True   # offline mode (Settings > Wi-Fi): only once it has joined Wi-Fi
        network.offline_mode, network.offline_retry = config.get("offline_mode") is True, config.get("offline_retry") is not False
        net.captive_rule()   # phones joining the setup hotspot are sent to the setup page
        net.wifi_awake()     # power saving off: it drops the broadcasts phones find the Matrix by
        threading.Thread(target=network.run_forever, args=(threading.Event(),), daemon=True, name="wifi").start()
    pairing = Pairing(config_path.parent / "paired-devices.json")
    fonts = Context().fonts
    address = netname.AddressScreen(fonts)   # the frame it gets is already the safe area
    setup = setup_screen.SetupScreen(fonts, lambda: network.status if network else None)
    from bongo import update_screen
    updating = update_screen.UpdateScreen(fonts, config_path.parent)
    live.overlay = netname.chain(updating.overlay, pairing.overlay(fonts), setup.overlay, address.overlay)   # an update going in, PIN, setup, address
    port = config["web"]["port"]
    started = float(round(time.time()))   # whole seconds: what it announces is what it compares (hub election)
    hub = None
    if hubs.available():   # every Matrix can be the hub at http://matrix.local (the longest-running one is)
        suffix = netname.mac_suffix()

        def whoami():
            name = (cfg.load(config_path).get("name") or netname.DEFAULT_NAME).strip() or netname.DEFAULT_NAME
            return hubs.Peer(suffix, name, netname.address() or "127.0.0.1", port, __version__, started)
        try:
            mdns = hubs.Zeroconf(netname.address, port, suffix)
            hub = hubs.Hub(whoami(), browse=mdns.browse, alias=mdns.alias, whoami=whoami)
            threading.Thread(target=hub.run, args=(threading.Event(),), daemon=True, name="hub").start()
        except Exception as error:   # no multicast here: the Matrix works fine without the hub
            logging.info("hub not started: %s", error)
    from bongo import playdates as visits   # pets from the household's other Matrixes come to play (bongo/playdates.py)

    def household():
        if hub is None:
            return []
        me = hub.me
        return [{"id": p.id, "name": p.name, "address": p.address, "port": p.port}
                for p in list(hub.peers.values()) if p.id != me.id and hubs.reachable(p.address, me.address)]
    playdates = visits.Service(netname.mac_suffix(), lambda: cfg.load(config_path), pairing, directory=household,
                               links_path=config_path.parent / "playdate-links.json")
    visits.install(playdates)
    threading.Thread(target=playdates.run, args=(threading.Event(),), daemon=True, name="playdates").start()
    app = create_app(modules=modules, live=live, pairing=pairing, config_path=config_path, logs=logs,
                     network=network, hub=hub, started=started, playdates=playdates)
    server = _bind(config["web"]["host"], port, app, make_server)
    threading.Thread(target=server.serve_forever, daemon=True, name="dashboard").start()
    logging.info("dashboard on http://%s:%s", config["web"]["host"], port)
    plain = (config["web"].get("port80", True) and port != 80
             and netname.redirect_server(80, port, config["web"]["host"], override=lambda: (
                 f"http://{net.SETUP_ADDRESS}:{port}/setup"
                 if network and network.status.state in ("setup", "joining") else None)) is not None)
    watch = netname.Watch(address, lambda: cfg.load(config_path), port, plain, __version__, started=started,
                          paired=lambda: bool(pairing.devices()))
    threading.Thread(target=watch.run, args=(threading.Event(),), daemon=True, name="network").start()


def _hardware(config):
    from bongo.panel import HardwarePanel, PanelBusy

    try:
        return HardwarePanel(**config["panel"])
    except PanelBusy as error:
        crashloop.take_back()   # (another program has the panel: not this start failing)
        sys.exit(f"bongo: {error}")


def follow_hardware(config: dict, load, live=None) -> None:
    """Settings > Device > Hardware (experimental): its helper and broker run only while it is on and the panel is up.
    Off, nothing of the hardware support is imported, unless it was on a moment ago (then it is stopped). ``live``:
    where a button's press goes while its module is on the panel."""
    if cfg.hardware_enabled(config) or "bongo.hardware.service" in sys.modules:
        try:
            from bongo.hardware import service
            service.follow(config, load, live)
        except Exception:  # noqa: BLE001 - hardware is never fatal: the panel plays on
            logging.warning("hardware couldn't be started", exc_info=True)


def stop_at_exit() -> None:
    """The display is stopping: the background tasks' ``stop`` first (its one I2C call still has Hardware), then
    Hardware, if it was ever on (one hook, however often it was switched on), then (its own hook) every module's process."""
    from bongo.sandbox import background
    try:
        background.stop_all()
    finally:
        service = sys.modules.get("bongo.hardware.service")
        if service is not None:
            try:
                service.stop(False)
            except Exception:  # noqa: BLE001 - stopping: nothing left to tell
                logging.warning("hardware couldn't be stopped", exc_info=True)


def sleeping_now(config_path) -> bool:
    """Whether the saved config says it is the Matrix's sleep hours right now (False: no sleep hours, or a config that can't say)."""
    try:
        from zoneinfo import ZoneInfo
        config = cfg.load(config_path)
        rule = Schedule.from_config(config)
        return bool(rule.sleeps and rule.asleep(dt.datetime.now(ZoneInfo(config["timezone"]) if config.get("timezone") else None)))
    except Exception:  # noqa: BLE001 - a config that can't say: not asleep
        return False


def notice_after_boot(live, wait: float = 300.0, sleep=time.sleep, clock=time.monotonic, asleep=lambda: False,
                      recheck: float = 60.0, text: str = PANEL["back"]) -> None:
    """Settings > Device, "Say when it comes back after losing power": "Back after a power cut" for 10 s, once the
    boot screen has had its turn (it always plays first), or after ``wait`` seconds whatever is on. In the sleep hours
    (``asleep()``) it waits for them to end first, and then shows once: it would light the panel at full brightness.
    ``text``: what it says (a safe start says "Safe start" the same way: bongo/crashloop.py)."""
    from bongo.health import line
    start = clock()
    while live.index is None and clock() - start < wait:
        sleep(1)
    while asleep():
        sleep(recheck)
    live.push(line(text))


def start_with_guard(config: dict, guard) -> None:
    """Take the panel settings the panel check says to run with, and the safe area with them: when it puts a trial back it
    also clears margins that no longer fit the old size, and keeping the margins loaded earlier would leave a safe area
    with nothing in it (a blank panel)."""
    started = guard.at_start()
    config["panel"], config["safe_area"] = started["panel"], started["safe_area"]


PLAYED = 50       # frames a config must show before a failure is no longer blamed on it (a few seconds)...
PLAYED_FOR = 10.0  # ...or seconds it has been playing (a slow screen draws few frames)


def tidy_config(config: dict, modules, path) -> list[str]:
    """``cfg.tidy``, but a config it can't make sense of (a hand edit: a list where a name goes) is played as it is, with the
    reason in the log: it is no reason for the display to stop, and the dashboard still shows the file to be put right."""
    try:
        return cfg.tidy(config, modules, path)
    except Exception:  # noqa: BLE001 - whatever is in the file
        logging.exception("old config: couldn't bring it up to date; using it as it is")
        return []


def keep_playing(config: dict, path, modules, live, play_config, wait: float = 10) -> None:
    """Play ``config`` until the dashboard saves another (``live.reload``), then that one, for ever.

    If a config can't even start (it fails before it has shown ``PLAYED`` frames), the last one that did
    play is shown instead, so the panel isn't left dark; the saved file is left as it is, so nothing you
    saved is lost (the dashboard still shows it, to be put right). A config that has been playing
    fine and then hits a problem isn't to blame: it is simply started again."""
    good, first = None, True   # the last config that played; the boot screen only plays at start-up
    while True:
        shown, since = live.shown, time.monotonic()
        try:
            play_config(config, first)
            good = config
        except Exception:  # never exit: the dashboard stays up so the config can be fixed
            logging.exception("can't play this config")
            if live.shown - shown >= PLAYED or time.monotonic() - since >= PLAYED_FOR:
                good = config                     # it played: start it again, after a moment
                first = False
                live.reload.wait(1)
            elif good is not None and config is not good:
                logging.error("the saved config can't play: showing the last one that did (the saved "
                              "one is kept, so it can be put right in the dashboard)")
                config, first = good, False
                continue
            else:
                live.beat()           # still alive, just nothing to show: not for the watchdog
                live.reload.wait(wait)  # nothing better to play: wait for a fix from the dashboard
        first = False
        if not live.reload.is_set() and good is config:
            continue                  # (started again after a problem, not a new save)
        asked = live.reload.is_set()
        live.reload.clear()
        live.skip.clear()
        if not crashloop.reloaded(Path(path).parent, Path(path), asked):
            continue   # a safe start whose settings are unchanged keeps its own; nothing asked: the same config again
        config = cfg.load(path)
        tidy_config(config, modules, path)
        logging.info("config reloaded")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="bongo")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    preview = sub.add_parser("preview")
    preview.add_argument("module")
    preview.add_argument("--style")
    preview.add_argument("--seconds", type=float, default=4)
    preview.add_argument("--out", default="preview.gif")
    preview.add_argument("--set", action="append", default=[], type=_setting, metavar="KEY=VALUE")
    preview.add_argument("--seed", type=int, default=1)
    preview.add_argument("--size", default="64x32", choices=("64x32", "128x32", "64x64"),
                         help="the panel to preview: 64x32 (default), 128x32 or 64x64")
    preview.add_argument("--safe-area", type=_margins, metavar="T,R,B,L",
                         help="preview inside a safe area; the hidden border is tinted")
    preview.add_argument("--reading", action="append", default=[], type=_reading, metavar="KIND=VALUE",
                         help="what ctx.reading(KIND) gives (temperature, humidity, pressure or light); the rest read "
                              "the samples (21.5 °C, 45 %%, 1013 hPa, 300 lx)")
    calibrate = sub.add_parser("calibrate")
    calibrate.add_argument("--margins", type=_margins, metavar="T,R,B,L",
                           help="try margins without saving (default: the config's safe_area)")
    calibrate.add_argument("--save", action="store_true", help="write --margins into the config")
    calibrate.add_argument("--out", help="save the test card as an image instead of showing it")
    calibrate.add_argument("--config", default=str(cfg.DEFAULT_PATH))
    update = sub.add_parser("update", help="check for, or install, a new version (see bongo/update.py)")
    update.add_argument("--apply", action="store_true", help="install it (the updater service runs this)")
    update.add_argument("--config", default=str(cfg.DEFAULT_PATH))
    hardware = sub.add_parser("hardware", help="extra hardware for imported modules (experimental, untested on real hardware)")
    hardware_sub = hardware.add_subparsers(dest="hardware_command", required=True)
    selftest = hardware_sub.add_parser("selftest", help="a report on the pins, the I2C bus and the helper, to send with Logs")
    selftest.add_argument("--config", default=str(cfg.DEFAULT_PATH))
    selftest.add_argument("--fake", metavar="FILE", help="use a fake bus described in FILE (for trying it out)")
    run = sub.add_parser("run")
    run.add_argument("--config", default=str(cfg.DEFAULT_PATH))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "run":   # first of all, before anything in a half-installed version can stop us getting here
        try:
            from bongo import update

            if update.resume():
                logging.warning("an update was cut short (a power cut?): asked the updater to finish it, or put the old version back")
        except Exception as error:
            logging.warning("couldn't check for an unfinished update: %s", error)
        import pathlib

        from bongo import events
        started_how = events.start(pathlib.Path(args.config).parent)   # warnings kept on the card, and how the last run ended
        from bongo.panel import panel_driver
        if driver := panel_driver():   # (before its try is noted: a second `bongo run` by hand is no failed start)
            sys.exit(f"bongo: the panel is already being driven by pid {driver}; stop it first (sudo systemctl stop bongo-matrix)")
        import signal

        safe_start = crashloop.begin(pathlib.Path(args.config).parent, pathlib.Path(args.config), events.boot_id())   # a try
        # systemctl stop/restart (and updates, and Restart in the dashboard) send SIGTERM: once the panel is up a stop on
        # purpose, before it how systemd ends a start that hangs; either way then treated like Ctrl+C, so the panel is
        # cleared and exit handlers run (the hub says goodbye on mDNS)
        signal.signal(signal.SIGTERM, crashloop.on_sigterm)
    modules = discover()
    if args.command == "run":
        from bongo import addons
        from bongo.sandbox import remote

        addons.register(modules)   # imported modules (Settings > Modules > Import): each runs in its own child process
        addons.keep_checking()     # ...and a look for newer versions once a day (nothing installs by itself)
        try:   # the same for the Matrix's own software: the Software card and the hub say when one is ready
            from pathlib import Path

            from bongo import update as updates

            from zoneinfo import ZoneInfo

            from bongo import schedule as schedules

            told = []

            def quiet() -> bool | None:   # the sleep hours: a good moment to install a downloaded update (None: it has none)
                try:
                    config = cfg.load(args.config)
                    tz = ZoneInfo(config["timezone"]) if config.get("timezone") else None
                    rule = schedules.Schedule.from_config(config)
                    return rule.asleep(dt.datetime.now(tz)) if rule.sleeps else None
                except Exception as error:   # noqa: BLE001 - a config that can't say: no sleep hours (said once)
                    if not told:
                        told.append(1)
                        logging.warning("couldn't work out the sleep hours for automatic updates: %s", error)
                    return None

            updates.keep_checking(lambda: cfg.load(args.config), Path(args.config).parent, quiet=quiet)
        except Exception as error:
            logging.warning("the daily look for a new version didn't start: %s", error)
        import atexit
        atexit.register(remote.stop_all)   # (and background.stop_all, once the panel is up: it runs first)

    if args.command == "list":
        for module in modules.values():
            print(f"{module.id:<16} {module.name:<20} styles: {', '.join(module.styles)}")
        return 0

    if args.command == "hardware":
        from bongo.hardware import selftest   # (only when asked for: the switch decides what it may touch)
        print(selftest.report(cfg.load(args.config), fake_path=args.fake))
        return 0

    if args.command == "update":
        from bongo import update

        config = cfg.load(args.config)
        if args.apply:
            result = update.apply(config)
            print(result["message"])
            return 0 if result["state"] in ("updated", "up_to_date") else 1
        url, branch = update.source(config)
        here, there = update.version(), update.latest(url, branch)
        print(f"running {here['short'] if here else 'unknown'}; {branch} at {update.shown(url)} is {there[:8]}")
        return 0

    if args.command == "preview":
        import random

        cols, rows = (int(n) for n in args.size.split("x"))
        area = SafeArea(**(args.safe_area or {}), panel_width=cols, panel_height=rows)
        from bongo.module import sample_readings
        ctx = Context(width=area.width, height=area.height, rng=random.Random(args.seed),
                      readings=sample_readings(given=dict(args.reading)))   # (a preview: samples, or --reading)
        style = modules[args.module].create(args.style, dict(args.set), ctx)
        panel = RecordingPanel(cols, rows)
        start = dt.datetime.now()
        for i in range(int(args.seconds * style.fps)):
            frame = style.render(start + dt.timedelta(seconds=i / style.fps))
            panel.show(area.place(frame, border=(45, 12, 12) if args.safe_area else (0, 0, 0)))
        panel.save_gif(args.out, fps=style.fps)
        print(f"wrote {args.out} ({len(panel.frames)} frames)")
        return 0

    if args.command == "calibrate":
        config = cfg.load(args.config)
        if args.margins:
            config["safe_area"] = args.margins
        area = cfg.safe_area(config)
        font = Context().fonts("tom-thumb")
        if args.out:
            from bongo.panel import led_look

            led_look(area.calibration(font)).save(args.out)
            print(f"wrote {args.out} ({area.width}x{area.height} visible)")
        else:
            panel = _hardware(config)
            print(f"showing safe area {area.margins} ({area.width}x{area.height}); Ctrl-C to stop")
            try:
                step = 0
                while True:
                    panel.show(area.calibration(font, step))
                    step += 1
                    time.sleep(0.6)
            except KeyboardInterrupt:
                panel.clear()
        if args.save and args.margins:
            cfg.save(config, args.config)
            print(f"saved safe_area to {args.config}")
        return 0

    from pathlib import Path

    from bongo.live import Live
    from bongo.overlays import Overlays
    from bongo.player import play

    if safe_start:   # it kept failing to start: the defaults, with the device's own panel and network settings (bongo/crashloop.py)
        config = crashloop.safe_config(Path(args.config))   # (never saved: the real config on disk is left as it is)
    else:
        config = cfg.load(args.config)
        for note in tidy_config(config, modules, args.config):
            logging.warning("old config: %s", note)
    try:
        from bongo import media

        if moved := media.adopt_old_uploads():
            logging.info("moved %d uploaded file(s) into %s", moved, media.UPLOADED)
    except OSError as error:  # read-only checkout under the service: leave them, log why
        logging.warning("couldn't move old uploads: %s", error)
    from bongo import panelguard
    guard = panelguard.Guard(args.config)
    panelguard.install(guard)
    if safe_start:
        guard.safe_start(config["panel"])   # (a trial that was running is set aside, the saved config left alone)
    else:
        start_with_guard(config, guard)   # panel settings that haven't worked yet are a trial (bongo/panelguard.py)
    problems = cfg.validate(config, modules)
    for problem in problems:
        logging.error(problem)
    live = Live()
    try:   # (only now: a second `bongo run` has exited above, and mustn't delete the temp file of an upload in the running one)
        if swept := media.sweep_partial_uploads():
            logging.info("removed %d half-done upload(s) left by a power cut", swept)
    except OSError as error:
        logging.warning("couldn't remove half-done uploads: %s", error)
    if config["web"]["enabled"]:
        _start_dashboard(config, modules, live, Path(args.config))
    panel = Fader(_hardware(config))  # day <-> night brightness glides instead of jumping
    import threading
    live.panel_up = True
    live.beat()   # starting up doesn't count against it
    follow_hardware(config, lambda: cfg.load(Path(args.config)), live)   # (now the panel is up, before any module's child starts)
    from bongo import addons as _addons
    _addons.repair()   # an install the power cut off (only now: a second `bongo run` has exited above, and mustn't undo a live install)
    from bongo import sdnotify
    sdnotify.notify("READY=1")   # systemd (Type=notify) counts the display started once its panel is up
    crashloop.ready()            # ...and from now a SIGTERM is a stop on purpose (bongo/crashloop.py)
    guard.display_up()           # a panel settings trial asks "keep these?" from now (bongo/panelguard.py)
    from bongo import health
    crashloop.Healthy(Path(args.config).parent, live).start()   # up for a while from here, showing frames: this start worked
    warnings_on = lambda: cfg.load(args.config).get("panel_status", True) is not False   # noqa: E731 - Settings > Device
    monitor = health.start()   # power and heat, once a minute (not a Pi: it stops at once, without a word)
    asleep = lambda: live.sleeping or sleeping_now(args.config)   # noqa: E731 - Sleep now, or the sleep hours
    lines = health.PanelLines(monitor, live.push, enabled=warnings_on, asleep=asleep)
    threading.Thread(target=lines.run, args=(threading.Event(),), daemon=True, name="health-panel").start()
    health.cap_journal()       # the system journal never fills the card (only on a Pi, as root; from its next start)
    threading.Thread(target=guard.watch, args=(threading.Event(),), daemon=True, name="panel-guard").start()
    from bongo.sandbox import background
    background.attach(live, modules, lambda: cfg.load(Path(args.config)))   # the controls an imported module may use
    background.sync(config)   # ...and the background tasks of the ones switched on (each in its own child process)
    import atexit
    atexit.register(stop_at_exit)   # (registered after remote.stop_all, so it runs before it)
    threading.Thread(target=live.watch, args=(threading.Event(),), daemon=True, name="watchdog").start()
    def play_config(config, first):
        follow_hardware(config, lambda: cfg.load(Path(args.config)), live)   # (after the panel is up; off: nothing loads)
        schedule = Schedule.from_config(config)
        if not first:
            schedule.boot = None  # the boot screen plays once, not after a dashboard save
        factory = cfg.context_factory(config)
        play(cfg.playlist(config, modules), modules, panel, factory,
             place=cfg.safe_area(config).place, schedule=schedule, live=live,
             overlays=Overlays.from_config(config, modules, factory))

    if safe_start and config.get("panel_status", True) is not False:   # "Safe start" once, after the boot screen
        threading.Thread(target=notice_after_boot, args=(live,), daemon=True, name="safe-notice",
                         kwargs={"asleep": asleep, "text": PANEL["safe"]}).start()
    if started_how == "power" and config.get("power_notice") is True:
        threading.Thread(target=notice_after_boot, args=(live,), daemon=True, name="power-notice",
                         kwargs={"asleep": lambda: sleeping_now(args.config), "text": power_cut(cfg.safe_area(config).width)}).start()
    try:
        keep_playing(config, Path(args.config), modules, live, play_config)
    except KeyboardInterrupt:
        crashloop.interrupted()   # (Ctrl+C takes its try back; SIGTERM has already decided)
        panel.clear()
    return 1 if problems else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:   # stopped while starting up: Ctrl+C takes its try back (bongo/crashloop.py)
        crashloop.interrupted()
        raise
