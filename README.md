# Bongo Matrix

<img src="bongo/web/static/logo.svg" alt="The Bongo Matrix logo: a round wall of coloured blocks" width="96">

A Raspberry Pi and a 64×32 HUB75 RGB LED panel, turned into a modular display: clocks, weather, a pet, news, a calendar,
your own pictures and more, all set up from a web page on your phone or computer.

The core knows how to play a playlist, and every screen lives in its own folder under `bongo/modules/`.

Licence: MIT, see [LICENSE.md](LICENSE.md).

## Quick start

You need a Raspberry Pi (a Pi Zero 2 W, 3 or 4 works), a 64×32 HUB75 RGB LED panel, an Adafruit RGB Matrix HAT or
Bonnet to connect them, and a 5 V power supply big enough for the panel. The defaults target exactly that setup
(hardware mapping `adafruit-hat-pwm`). That mapping needs the HAT's GPIO4–GPIO18 jumper soldered (the usual flicker fix); without the jumper, use `adafruit-hat` instead (Settings → Device → Advanced: panel, once the dashboard is up). Anything else is a setting (see [Panel settings](#panel-settings)).

Pick one way:

| | Way | Choose it when | |
| --- | --- | --- | --- |
| **1** | [Raspberry Pi, installed directly](#way-1-raspberry-pi-installed-directly-recommended) | You want a Matrix on your desk. | **Recommended** |
| 2 | [Docker on a Raspberry Pi](#way-2-docker-on-a-raspberry-pi) | You already run your other services in containers. | |
| 3 | [Try it without a panel](#way-3-try-it-without-a-panel) | You want to see the screens first, on any computer. | |

Way 1 is recommended: it is the one the rest of this README describes, and the only one that can update itself from the
dashboard.

### Way 1: Raspberry Pi, installed directly (recommended)

1. **Install Raspberry Pi OS Lite**, Bookworm or newer (64-bit is best), with Raspberry Pi Imager. In its settings, set the user name
   to `admin`, turn on SSH and enter your Wi-Fi. (The service file in step 6 expects `/home/admin/matrix`; for any other
   user name, change the paths in it.) Put the Pi on the HAT with the panel connected, power it and log in over SSH.
2. **Install what it needs:**

   ```bash
   sudo apt update
   sudo apt install -y git python3-venv python3-dev build-essential cmake ffmpeg
   ```

   (`ffmpeg` is only for video in the Media screen.)
3. **Get Bongo Matrix:**

   ```bash
   git clone -b main https://github.com/SpaceWaffle42/BongoMatrix /home/admin/matrix
   cd /home/admin/matrix
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
4. **Install the panel driver.** Bongo Matrix draws through [hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix)
   and its Python package, `rgbmatrix` (it needs Python 3.11 or newer, which is why step 1 says Bookworm). Install it into the
   venv, without `sudo`:

   ```bash
   cd /home/admin
   git clone https://github.com/hzeller/rpi-rgb-led-matrix
   /home/admin/matrix/venv/bin/pip install ./rpi-rgb-led-matrix
   ```

   That driver is a separate program under the GPL-2.0 licence and is not part of this repository, which is MIT. Bongo
   Matrix only loads it when it runs on a panel. Anyone who passes on a device or image that has the driver built in has
   to include the driver's licence and offer its source, as its licence says.
5. **Turn the Pi's own sound off** (the panel driver and the sound chip use the same hardware, which makes the picture
   flicker): add `dtparam=audio=off` to `/boot/firmware/config.txt` (older systems: `/boot/config.txt`), then `sudo reboot` and log in again.
6. **Start it at boot:**

   ```bash
   cd /home/admin/matrix
   mkdir -p data
   sudo cp deploy/bongo-matrix.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now bongo-matrix
   ```

   You don't need a config file: the dashboard sets everything (`config.example.json` shows the file's format).
   To run it by hand instead, once: `sudo ./venv/bin/python -m bongo run`.
   The display needs its dashboard (`web.port`, 5000 by default): it starts the dashboard before the panel, and if that
   port stays taken after a few tries the display stops and systemd starts it again.
7. **Open the dashboard.** The panel shows the Matrix's address. On the same Wi-Fi open `http://matrix.local` (it lists
   every Matrix on the network) or `http://<its name>.local`. If `.local` names don't work on your device, use the numbers the panel shows: `http://<IP address>:5000`. Then pair the browser with the PIN the panel shows.
   Up to 8 phones and browsers can be paired (Settings → Paired devices lists them and removes one). When all 8
   places are taken, the right PIN doesn't lock a new one out: it offers to remove the device used least recently
   (its name, when it was paired and last seen are shown). Choose that and the panel shows a second code with
   **REMOVE?** and that device's name; typing it on the same browser removes that device and pairs this one in one
   go. Nothing is removed without that code.
8. **Allow it to update itself** (optional, once):

   ```bash
   cd /home/admin/matrix
   sudo cp deploy/bongo-update.path deploy/bongo-update.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now bongo-update.path
   ```

   Settings → Software then shows when a new version is ready and installs it (see [Updates](#updates)).

If the picture is blank or the wrong size, or the colours are wrong, see [Panel settings](#panel-settings).

### Way 2: Docker on a Raspberry Pi

For a Pi that already runs Docker. Use 64-bit Raspberry Pi OS: the container's packages are built for it. Set up the Pi
as in Way 1, steps 1 and 5 (the user name only matters for Way 1; turn the sound off on the Pi itself), and install
[Docker Engine with the Compose plugin](https://docs.docker.com/engine/install/debian/) and git (`sudo apt install -y git`). Then:

```bash
git clone -b main https://github.com/SpaceWaffle42/BongoMatrix
cd BongoMatrix
mkdir -p data
sudo docker compose up -d --build
```

The first build compiles the panel driver and takes a while on a small Pi. The container runs privileged with host
networking, because the panel driver needs the GPIO pins and the dashboard, `matrix.local` and the Matrices list need the
Pi's own network. Settings, uploads and pairings are kept in `./data` (the files in it are owned by root, as the container writes them), so a rebuild keeps them. Then open the dashboard as in
Way 1, step 7.

Things to know:

* **Wi-Fi comes first.** The Wi-Fi setup page (below) changes the Pi's own network, which a container can't do. Join the
  Pi to your Wi-Fi in Raspberry Pi Imager, or with `nmcli`, before you start it.
* **Restart by hand.** Settings → Device → Restart (and "Save and restart the display" after a panel setting) only work on a
  Pi that runs the display as a service, so in a container they say so. After changing a panel setting, run
  `sudo docker compose restart matrix`. The "Keep these panel settings?" question still appears, but when it puts the old
  settings back it can't restart the display for you: run that command again.
* **Imported modules haven't been tried in a container yet.** The protective jail they run in has only been tested on a Pi
  running the display as a service (Way 1). Until that is checked, use Way 1 if you want to import modules.
* **Update by rebuilding:** `git pull && sudo docker compose up -d --build` (Settings → Software can't show the commit in a container). The Update button in Settings → Software needs the
  updater service of Way 1 and does nothing in a container.
* `sudo docker compose logs -f matrix` shows what it says; `sudo docker compose down` stops it.

### Way 3: Try it without a panel

On any computer with Python 3 and git (Linux, macOS or Windows with WSL). Previews are LED-look GIFs rendered by exactly the code
that drives the panel, so what you see is what the panel would show.

```bash
git clone -b main https://github.com/SpaceWaffle42/BongoMatrix
cd BongoMatrix
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python -m bongo list
./venv/bin/python -m bongo preview clock --style lava_metro --out metro.gif
./venv/bin/python -m bongo preview clock --style lava_classic --set 'palettes=["fire_burst"]'
./venv/bin/python -m bongo preview clock --style lava_metro --size 128x32 --out wide.gif
```

`list` shows every screen and its looks (styles). `--size` picks the panel to preview: `64x32` (the default), `128x32` or `64x64`. Each `preview` writes a GIF (the first one `metro.gif`, the second one prints its path); open it in any image viewer or browser. The panel driver
is not needed. The dashboard itself needs the panel, so run it on the Pi (Way 1 or 2).

## First steps in the dashboard

* **Wi-Fi without a keyboard or SSH.** A Matrix with no Wi-Fi it knows opens a `Matrix-Setup-XXXX` network (the panel shows
  its password and a join code), and a phone that joins gets the setup page. Once on Wi-Fi it answers at
  `http://<its name>.local`, shows its address on the panel when that changes, and every Matrix on the network is listed at
  `http://matrix.local`. See [docs/NETWORK.md](docs/NETWORK.md), including what to test on a real Pi.
* **The playlist.** The dashboard's Playlist page lists what the panel plays, in order, with how long each lasts. An empty
  playlist plays every screen in its default look.
* **Settings** holds everything else: the panel (below), the time zone and location, Wi-Fi, brightness, sleep hours,
  backups and updates.

## How it fits together

```
bongo/
  module.py      the contract: Module, Style, Context
  registry.py    finds every folder in bongo/modules/ that exposes MODULE
  player.py      plays a playlist of (module, style, settings, seconds)
  panel.py       HardwarePanel (rgbmatrix) and RecordingPanel (previews)
  panelguard.py  the way back from panel settings that leave the panel blank
  fonts.py       pixel-exact BDF fonts from resources/fonts
  config.py      data/config.json: panel, timezone, playlist
  safe_area.py   margins for a frame that hides the panel edges
  schedule.py    splash, sleep hours and brightness
  daylight.py    Follow daylight: the brightness through the day from the sun at the Matrix's location
  schema.py      setting types inferred from defaults, for validation and the dashboard
  media.py       the media library: built-in/ (shipped) and uploaded/ (from the dashboard)
  holidays/      offline holiday rules (Easter, bank holidays, "last Monday in May")
  live.py        what's on now, shared between the player and the dashboard
  panelpreview.py  the editor's unsaved draft held on the panel for a while (Preview on the panel)
  web/           the dashboard: JSON API + a small single-page app (pair with a PIN)
  modules/       one folder per screen (table below)
```

A **module** is one idea (a clock, the weather). A **style** is one look of that module. Styles share the module's settings
(time format, alignment) and add their own. Picking a style is just a playlist setting:

```json
{"module": "clock", "style": "lava_metro", "seconds": 30, "settings": {"palettes": ["ocean"]}}
```

A playlist entry can also be given times of day (in the dashboard: its Timing card, **When it plays**):

```json
{"module": "weather", "seconds": 20, "times": [{"from": "08:00", "to": "10:00"}, {"from": "20:00", "to": "22:00"}]}
```

It then plays only inside them (up to 4; `"from"` after `"to"` runs past midnight; left out, it plays all day). The one on
the panel finishes its seconds, the sleep hours still win, and if nothing is set to play the panel is blank until something
is. The dashboard warns about such a gap before you apply it.

**Settings → Schedules** has two more switches, both off to start with (off, the Matrix plays as above):

- **Playlists by time of day**: besides Main, up to 8 playlists, each with its own hours and days (Morning, weekdays
  06:00-09:00; Evening, 17:00-23:00). There is still one set of screens, in one order: each screen is ticked into the
  playlists it plays in (on the Playlist page, a tab per playlist). The sleep hours come first; then the playlist whose
  days and hours are now (when two overlap, the more specific one, the one with fewer hours in its week, plays; a tie
  goes to the one further left); else Main. If the one that's on has nothing to play just then, Main plays instead.
  **Play Evening now** (the Now page) plays a playlist early, until the next scheduled change, even across a restart.
  Switched off, one playlist plays all day (Main, or the one you pick); the others are kept, and screens ticked only
  into them pause meanwhile. A playlist whose From and Until are the same plays all day on its days. A tick into a
  playlist that has been deleted doesn't count: a screen left with none plays in Main. Backups carry the playlists,
  the switches and each screen's days and ticks (never Play now); a backup made before them still restores.
- **Days for each screen**: a screen's When it plays gets **On these days** beside its times (a time past midnight
  counts from the day it starts). Off, the days are kept but ignored, and times of day work as before.

```json
"schedules": {"playlists": true, "days": true},
"playlists": [{"id": "evening", "name": "Evening", "from": "17:00", "to": "23:00"}],
"playlist": [{"module": "announcements", "days": ["sun"], "times": [{"from": "18:00", "to": "22:00"}], "playlists": ["main", "evening"]}]
```

See [docs/MODULES.md](docs/MODULES.md) to write a module and [docs/NETWORK.md](docs/NETWORK.md) for how Matrices find each
other and share their version.

## Modules

| Module | Styles | What it shows |
| --- | --- | --- |
| Clock | lava_classic, lava_metro, big, flip, seven, nixie, nixie_seconds, word_grid, word_lines, dial, minimal, binary, pet, tree, garden, lake, city | Every clock face in one place, in groups. **Lava**: time and date over moving wax; lava_classic has outlined, blurred blobs and 27 palettes, lava_metro is wax that rises and sinks with a soft glow and hot core, clean type and 5 gradient palettes (magma, ocean, aurora, synthwave, mono). **Digital**: big, split-flap and seven-segment. **Glass tube**: nixie tubes. **Word**: a letter grid or typed-in lines ("twenty five past seven"). **Analogue**: a dial and a minimal wide face. **Binary**: BCD dots. **Pet**: a clock your pet visits now and then (walks by, naps on it, bats a ball, sits on the colon). **Seasonal tree**: an apple tree (or an oak) between the hour and the minutes that comes into leaf, blossoms, fruits and drops its leaves day by day (Northern or Southern hemisphere), takes its weather from the last OpenWeather reading a Weather screen fetched, and is visited by a robin, butterflies (five kinds: alone, chasing each other in pairs, settling on a flower, or a few dancing together) and fireflies; every picture is an Animator drawing (`tree_apple`, `tree_oak`, `tree_robin`...). **Seasonal garden**: a cottage border behind a picket fence (snowdrops, crocuses, daffodils, tulips, foxgloves, a rose, lavender, sunflowers, asters) that comes up, flowers and dies back plant by plant through the year, with a holly red with berries in winter, a bird bath that freezes in a hard frost and a spade the robin stands on; the same weather and hemisphere as the tree, and visitors that come and go: the robin, butterflies, bumblebees, a blackbird after a worm, snails in the wet, a hedgehog at night and glow-worms in early summer (`garden_scene`, `garden_plants`, `garden_hedgehog`...). **Seasonal lake**: a still lake between two clumps of reeds that come up green, stand tall with their bulrushes, turn to straw and stand bleached through the winter, with water lilies in summer, leaves drifting in autumn and ice at the edges in a hard frost; the same weather and hemisphere as the tree (rain rings the water, mist on a still autumn morning), and visitors that come and go: mallards flying in to swim and dabble, a duck with her ducklings in spring, a heron now and then, dragonflies, bats at dusk and a jumping fish (`lake_scene`, `lake_drake`, `seasonal_bat`...). **Seasonal city**: a street of five buildings, the office tower in the middle, whose windows light up through the evening each in its own time and go dark late (a few stay on all night, some come on before a winter sunrise, a television flickers gently); the tower's offices are lit in the working day's darkness on weekdays and go dark floor by floor by seven; festive lights from 1 December to Twelfth Night; street lamps at dusk, a UK traffic light (red, red and amber, green, amber) that the one-way traffic stops and queues for, busiest in the rush hours; street trees through the seasons; the same weather and hemisphere as the tree (a wet road shines, snow on the roofs, fog hides the upper floors, lightning catches the skyline); people walking along the pavement, busiest at rush hour and lunchtime, waiting at the crossing; and visitors that come and go: pigeons on a ledge, a winter gull, bats on summer evenings, a plane's lights (`city_scene`, `city_car`, `seasonal_bat`...). 12 or 24 hours. |
| Ambient | digital_rain, starfield, fire, plasma, rain_on_glass, aurora, fireflies, ocean, snow, life, sand, starlings, maze, pipes | Calm moving pictures with nothing to read, grouped Retro, Sky, Weather and Patterns. Each is a small simulation that fills the safe area; `speed` (0.25-4) sets the pace. Snow melts, sand drains, mazes and pipes start again on their own. |
| QR code | standard, wifi_guests, call_or_text, two_codes, code_only, code_and_message (+ `corner` overlay) | A real scannable code, one LED per module, with a label and the address scrolling underneath: a link, guest Wi-Fi (joins without typing), a number to call or text, two links side by side, a bigger code alone (about 50 characters), or swapping with a big message. Links too long to fit are refused on save with how much to cut. |
| Spotify | cover, backdrop, vinyl (+ `ticker` overlay) | What's playing: the cover, title and artist (scrolling when long), time and progress in the cover's colour. Greys out when paused and hands over to the next screen after a while, or at once when nothing plays. Sign in once in Settings → Spotify with your own Spotify app's Client ID (Development Mode; the app owner needs Premium). |
| Weather | overview, ticker, forecast, days, classic | Current conditions, high/low, the next few 3-hour slots and the next few days from OpenWeather (free API key, Settings → Weather; opens on their credit). |
| Text | static, scroll | Your own message, centred or scrolling. |
| Media | fit, fill, pixel | Images, animated GIFs and short videos (first 15 s, needs `ffmpeg`) from the media library; `pixel` scales pixel art crisply. |
| Announcements | banner, card, flash | Notices scheduled by date, weekday and hour; several rotate. |
| News | ticker, headline, story, picture | Headlines from RSS/Atom feeds, newest first; `story` puts the headline on a row of its own with the story's text moving up below it; `picture` shows the story's thumbnail beside it. A feed must be an http(s) address that really serves RSS or Atom; the dashboard checks new feeds when you save. Thumbnails are only fetched from public internet addresses, so a feed on your home network (a LAN address) shows its stories without pictures. Each feed can have word filters: only stories that mention, and never show stories that mention, the words or phrases you list. |
| Calendar | Today: page, desk, date_line, week · Month: month, numbers, dots, year · Progress: progress, rings, weeks, percent · Countdown: countdown_days, countdown_clock, countdown_flip, countdown_ring, countdown_tearoff | One list of your dates (once, every year or a holiday; time, message, icon, colour) shown on the calendar looks; the countdowns count down to the soonest (or, with none, the next ticked holiday). |
| Pet | life, idle, eating, napping, playing, zoomies, … | Mochi the cat, or one of the other animals, in her home. Life plays the ticked modes through the day; the `wander` overlay walks her across other screens. Pick her and name her on the Pet page (Settings → Modules → Pet). |
| Sky | moon, sun | Moon phase and next full/new moon; today's sun arc with sunrise and sunset. |

Modules made for the Matrix by its author, to import from Settings → Modules → Import:
https://github.com/SpaceWaffle42/BongoMatrix-imports.

## Adding hardware (experimental)

A Matrix can offer sensors and buttons wired to its Pi to modules you import. This is **experimental and untested on
real hardware** (nobody has tried it with a real sensor or button yet), and it is **off by default**.

* **What it does:** a module can read the room's temperature, humidity, air pressure or light from a sensor you set
  up once (SHT3x, SHT4x, AHT20, BME280 or BH1750, each marked "unverified"), and take short presses of a button you
  wire up. With a second tick at import, a module can also watch a switch or talk directly to one I2C device. Each pin
  and address you give a module is that module's alone.
* **What it doesn't:** Bongo itself does nothing with them: a sensor or a button does nothing until a module you
  installed uses it. There is no output of any kind (no LEDs, relays or buzzers), no SPI or UART, and nothing new is
  installed on the Pi.
* **Switching it on:** Settings → Device → Hardware. While it is off, none of it runs. On, the Hardware box shows the
  free pins, I2C and which module has what; give each module its pin or address in its card under Settings → Modules.
* **I2C** (for sensors) is off on a new Pi. Sign in to the Pi, run `sudo raspi-config`, choose Interface Options, then
  I2C, then restart the Matrix. Then press **Look for I2C devices** in the Hardware box, and **Set up as a sensor**.
  Buttons work without it.
* **Wiring:** on the Adafruit HAT or Bonnet the free pins are GPIO 19 (header pin 35) and GPIO 25 (pin 22), and
  GPIO 7–11 while SPI is off; the Hardware box lists them. Wire a **button between its pin and ground**: the pin is
  pulled up, and a press is when it falls. Sensors go on SDA (pin 3) and SCL (pin 5). A BH1750 light sensor must have
  its **ADDR pin low (address 0x23)**. 0x68 is the HAT's clock and is never offered, nor are 0x00–0x07 and
  0x78–0x7F (reserved by the I2C standard) or an address a kernel driver already has.
* **Be careful:** 3.3 V only into a pin, never 5 V; at most 16 mA a pin; a resistor of about 1 kΩ in series on an
  input line; short wires, away from the panel's ribbon cable; power off while wiring. A module you let talk to a
  device directly can change its settings, and some changes can damage it for good: the import review says so.
* **Flicker hasn't been measured.** If you wire something up, watch the panel for shimmer, uneven brightness or a
  stutter, and compare with Hardware switched off. Then, with the display playing, run the selftest
  (`sudo ./venv/bin/python -m bongo hardware selftest` in `/home/admin/matrix`; with Docker,
  `sudo docker compose exec matrix python -m bongo hardware selftest`). Its report is printed, not kept in the logs:
  copy it and send it, with the file from **Logs → Download logs** and a note of what you wired, to the project's
  [GitHub issues](https://github.com/SpaceWaffle42/BongoMatrix/issues).

To write a module that uses hardware, see [docs/HARDWARE.md](docs/HARDWARE.md) and "Hardware (experimental)" in
[docs/MODULES.md](docs/MODULES.md).

## Panel settings

Everything about how the panel is wired and driven is in **Settings → Device → Advanced: panel**, a closed box that shows
what the display is running now beside each field:

* **Size and wiring:** rows, columns, chained panels, parallel chains and the hardware mapping (the default is one 64×32
  panel on an Adafruit HAT/Bonnet, `adafruit-hat-pwm`, which needs the HAT's GPIO4–GPIO18 jumper soldered; without it use `adafruit-hat`). The whole display must be at least 32 wide and 16 high.
* **Timing:** GPIO slowdown and a refresh limit. A slowdown that is too high refreshes slowly, which shows as flicker. If
  the flicker is uneven, try a refresh limit of 120 Hz, then lower.
  For a brightness wobble on a slow Pi (a Pi Zero 2 W, say), try the refresh limit first. If that alone doesn't fix it,
  there are three PWM settings, each empty (the panel driver's own value) unless you set one: **Colour depth** (1–11
  bits, default 11) and **Dither** (0–2 bits, default 0) raise the refresh rate when you lower the bits or add dither,
  with fewer shades and a slightly dimmer picture; a longer **Shortest pulse** (50–3000 ns, default 130) cuts ghosting
  but refreshes more slowly. They can't blank the panel, so they don't ask to be kept, but too few bits or too long a
  pulse can make the picture look wrong or flicker, and very few colour bits with a low brightness (at night, or dimmed
  by Follow daylight) can make the panel look fully black: empty the field and restart to go back.
* **Colour order:** the order your panel's red, green and blue are wired. Red, green and blue bars show on the panel while
  the box is open.

These are read once when the display starts, so a change needs a restart (the page does it for you). A wrong size or
mapping can leave the panel blank, so changing one of those asks first and then asks **Keep these panel settings?** for 60
seconds once the display is back. Say nothing, press **Go back now**, or have the display fail to start, and the Matrix
puts the last settings that worked back and restarts. The dashboard says so, and offers **Restore last working settings**.

Brightness and Follow daylight stay in the main panel card above it. If the frame around the panel hides its edges, set
`safe_area` in the config (margins in pixels), and modules then draw only in the visible part. Find the right margins with
the test card. Stop the display first, because the test card needs the panel to itself: `sudo systemctl stop bongo-matrix`,
then, in `/home/admin/matrix`, `sudo ./venv/bin/python -m bongo calibrate --margins 1,2` (top/bottom, left/right; or four values T,R,B,L), add
`--save` when it lines up, then `sudo systemctl start bongo-matrix`. With Docker: `sudo docker compose stop matrix`,
`sudo docker compose run --rm matrix python -m bongo calibrate --margins 1,2 --save`, `sudo docker compose start matrix`.

## Media, Splash and Sleep

Media comes from two folders: `built-in/` (`resources/media/built-in`, shipped with the project, holding only screens:
`splash_*` files are built-in Splash screens and `sleep_*` files are built-in Sleep screens) and `uploaded/` (`data/uploads`,
added from the dashboard under Settings → Media library, up to 50 MB a file and 1 GB in all). Anything you upload can also be a
Splash, boot or Sleep screen, whatever it's called; a built-in screen only goes on its own. Settings name files as
`built-in/sleep_default.gif` or `uploaded/holiday.mp4`; nothing outside those folders can be shown.

**Splash and Sleep.** Put a Splash item anywhere in the playlist: each time it comes round it shows the next file from the
ones ticked in Settings → Splash (a shuffled list), a GIF or video for exactly one pass. A **boot screen** can also be picked
to play once at start-up. Sleep dims the panel between two times and shows one of its ticked files, picked at random each
night and kept until morning; whatever is playing stops when sleep starts.

**Custom Lava palettes** (Clock) are a name and three colours (background, wax, highlight), added in the module editor. Both
styles use them: Classic directly, Metro works out its gradients from the three colours. Every pass picks one palette at
random from the built-in ones you have ticked plus your custom ones that are switched on.

## Back up and restore

Settings → Back up and restore downloads one file, `<name>-matrix-YYYY-MM-DD.bongo.json`: the playlist and every screen's
settings, Splash, Sleep, the boot screen, location and time zone. Restore it on the same Matrix or another one: choosing the
file shows what it would replace and keep, and what to know first; nothing changes until you press Restore, and then all of it
does or none. Never in a backup: API keys, Spotify's sign-in, calendar links, a module's passwords and tokens, paired
browsers, Wi-Fi, brightness. Media files aren't in it either (screens name them, and the restore says which to upload again).
A backup from a newer version is refused: update first.

## Updates

The version number follows [Semantic Versioning](https://semver.org) (`MAJOR.MINOR.PATCH`): a new major number for a
breaking change, a new minor number for new functionality that doesn't break anything, a new patch number for a fix.
Settings → Software shows the running version (`v1.2.0`, or `v1.2.0.<branch>` when updates come from a branch other than
`main`, with the date and short id of the commit), checks for a new one and pulls it. (With Docker, update by rebuilding: see Way 2.)

This is the updater of Way 1. The display service can only write to `data/`, so it never replaces its own code: it leaves a
request in `data/update-request.json`, and the updater (`deploy/bongo-update.path` + `deploy/bongo-update.service`) fetches
the branch, installs it, reinstalls packages if `requirements.txt` changed, restarts the display and waits for the dashboard to
answer. If the new version doesn't start, it puts the old one back. The display also looks for a new version by itself, five
minutes after it starts and then once a day (sooner again after a look that failed).

Unless Settings → Software → "Update automatically when it starts" is switched off (it is on by default), a new version it
finds is downloaded and installed by itself: at once after a start, or in the sleep hours when it was found later (the first
look waits a random extra time of up to 30 minutes, so a house of Matrices doesn't restart together). With it off nothing
installs by itself, but the Software card says one is ready, and so does its card on the hub (`http://matrix.local`), with an
**Update…** button that opens this card to confirm it. `./venv/bin/python -m bongo update` checks from the command line.

An update replaces the code, not the files in `/etc/systemd/system`: when a file in `deploy/` changes (the updater's
`TimeoutStartSec`, or the display's own `bongo-matrix.service`, say), copy it again with the commands of Way 1, step 6 (the
display) or step 8 (the updater), then `sudo systemctl daemon-reload`. A unit that is not copied again keeps working as it was, without the change. A Matrix with
its dashboard switched off (`web.enabled: false`) is never updated: the updater judges a new version by asking the dashboard
how the restarted display is, so the update is refused, with that reason in its status, and the Matrix stays as it is.

A Matrix that downloads updates by itself keeps a second, bare copy of the history in `data/staging.git` (about the size of the
checkout's own `.git`), so that each download fetches only what is new. It can be deleted (`rm -r data/staging.git`) to free
the space; the next download then fetches everything again.

Updates come from `main` of https://github.com/SpaceWaffle42/BongoMatrix. No sign-in is needed or sent: a Matrix's own git
settings never give that address a token. Settings → Software → Advanced can point a display somewhere else (your own fork,
say); it warns first, because whatever is at that address runs on the display.

**Beta channel.** The `prod_device` branch of that repository is built from every change that passes its checks and is where
new work arrives first; `main` is the release, moved up from `prod_device` by hand. To follow the beta, open Settings →
Software → Advanced and set the branch to `prod_device` (the version then reads `v1.2.0.prod_device`); set it back to `main`
to return to releases.
