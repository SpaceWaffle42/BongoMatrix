# Extra hardware for modules (experimental)

> **Experimental, untested on real hardware.** Nobody has yet used this on a real Pi with a sensor or a button wired
> up. Everything here is checked only by the tests, on a fake I2C bus and a fake GPIO chip. The tests that run the
> real jail need root, so CI skips them; they are run by hand as root before a release. Two worked examples (a room
> thermometer with a button; an SCD40 CO2 sensor) are in MODULES.md, "Hardware (experimental)".

## What it is

A Matrix can offer sensors, buttons and other devices wired to its Pi to **imported modules**. Bongo itself does
nothing with them: a part you wire up does nothing until a module uses it.

- It is **off by default**: Settings > Device > Hardware, labelled "Experimental, untested on real hardware". Off,
  nothing runs: no helper, no device reader, nothing scanned.
- A module asks for hardware in its `bongo-module.json` under `"abilities": {"hardware": ...}`, with `"api": 3`
  (see MODULES.md, "Hardware (experimental)" and "An older Matrix"). An older Matrix refuses it at the import review.
- **Known kinds**: readings (temperature, humidity, pressure, light) from sensors the owner sets up once and shares,
  and buttons (short presses), each button given to one module. See "Readings and buttons" below.
- **Direct access** (experimental): `gpio_in` (a switch's edges) and `i2c` (one device, at the addresses you list),
  up to 4 inputs and I2C devices together. It needs `"background": true`, and the owner must tick a **second tick** at import ("Let it talk to these devices
  directly"). Each pin and address belongs to one module. A module never sees a bus, an address or a pin: only its
  own names ("co2", "door"). The owner gives each one a pin or an address in the module's card.

## Wiring: be careful

- 3.3 V only into a pin, never 5 V. At most 16 mA per pin, 50 mA for all pins together.
- A series resistor of about 1 kΩ on input lines. Short wires, kept away from the panel's ribbon cable.
- Power off while wiring. Expect read glitches when a shared supply dips.
- Never PWM, tones, NeoPixels, 5 V logic, software I2C or `pigpio`. There is no GPIO output at all.
- On the Adafruit HAT and Bonnet, **GPIO 19 (header pin 35) and GPIO 25 (header pin 22)** are free inputs, and so
  are GPIO 7-11 (header pins 26, 24, 21, 19 and 23) while SPI is off. The Matrix checks that each time the hardware
  helper starts. Every other pin belongs to the panel, the GPIO4-GPIO18 jumper, the HAT's ID chip, I2C or the UART.
  Another panel wiring, or more than one parallel chain, gets no GPIO at all; I2C still works. The Hardware box
  lists the free pins.
- **A button goes between its pin and ground.** The pin is pulled up, and a press is the falling edge.
- I2C is bus 1 (SDA header pin 3, SCL pin 5) at the Pi's default 100 kHz. 0x68 is the HAT's clock, and 0x00-0x07
  and 0x78-0x7F are reserved by the I2C standard: none of them is ever offered. The owner switches I2C on with
  `sudo raspi-config` (Interface Options, I2C), then restarts the Matrix.
- "Look for I2C devices" in the Hardware box doesn't probe 0x30-0x37 or 0x50-0x5F, so a device there isn't listed. A
  module that asks for one can still be given it.

## Things to know as an author

- **Clock stretching is unreliable on the Pi** *(unverified on hardware)*: use your chip's no-stretch commands where
  it has them (SHT3x has them).
- **Direct access is for your background task only.** Each call can hold the bus for up to 1 s. While your tick
  waits on the bus, **your own screen freezes on its last frame**, because your screens and your background task
  share one process. Other modules' screens are never affected.
- **Limits** (v1, tuned later from real reports): 32-byte writes, 64-byte reads, 5 transactions a second, one
  request at a time, 10 % of bus time over 10 s (25 % for all modules together). A module that keeps wedging the
  bus loses direct access for 30 minutes, inputs included, and its card says so. Details under "I2C devices".
- **Risky addresses** are allowed with a warning the owner sees: EEPROMs at 0x50-0x57 ("It can overwrite the data
  stored on this chip") and 0x36, 0x6A and 0x6B, which are often power or charging chips. They are never suggested
  as defaults. Say in your description why you need one.
- **What you can break.** Your module can change its own device's settings, wear out its stored settings, move it to
  another address or leave it stuck until a power cycle. Some of that can be permanent: overwritten EEPROM data,
  one-time-programmable bits, lost calibration. The owner is told this at the second tick.
- **Previews.** The import's try-out gets sample readings (21.5 °C, 45 %, 1013 hPa, 300 lx) and no direct access
  (`HardwareError("not on a preview")`). A dashboard preview of an installed module shares its live process, so it
  may show what your background task really read.
- **Hardware off.** Your module still installs and runs. Its card says "Hardware is off on this Matrix", its
  readings are None, no presses come, and direct access gets `HardwareError("hardware is off")`. Switching Hardware
  on or off restarts the process of a module with direct access (your background task's `stop`, then `start` again).

## Readings and buttons (known kinds)

```python
r = self.ctx.reading("temperature", max_age=300)   # in a screen: a Reading, or None
r = self.reading("humidity", max_age=300)          # in a background task: the same

class Big(Style):
    def press(self, name):                         # a short press of a real button, while this screen is on the panel
        if name == "swap":
            self.humidity_first = not self.humidity_first
```

- `reading(kind, max_age=None)` gives the latest `Reading(value, unit, at, ok)` for "temperature" (°C), "humidity"
  (%), "pressure" (hPa) or "light" (lx). `at` is when it was read (a timestamp, as `time.time()`). If the last read
  failed, or the hardware helper is down (it restarts by itself), `ok` is False and `value` is None. It gives None when your manifest doesn't ask for that kind, Hardware is
  off, no sensor of that kind is set up, or it was read more than `max_age` seconds ago.
- The shared sensors are read every 10 seconds. The owner sets each one up once in the Hardware box ("Look for I2C
  devices", then "Set up as a sensor"), and every module that asks for its kind reads it. With two of a kind, your
  card lets the owner pick one (none picked: the first).
- The drivers: SHT3x (0x44, 0x45), SHT4x (0x44-0x46), AHT20 (0x38), BME280 (0x76, 0x77; pressure too) and BH1750
  (light, only at 0x23: its ADDR pin low). Each is marked "unverified" until real reports come in. A read whose
  check fails (a CRC, a chip id) or whose value is impossible (a temperature over 125 °C) counts as a failed read
  ("the sensor's answer didn't check out"). New drivers come only by pull request to the Matrix itself.
- **Buttons**: short presses only, each button given to one module and debounced by the Matrix. A press goes to
  `Style.press(name)` while one of your screens is on the panel, otherwise to your background task's `press(name)`
  just before its next tick. A module without a background task gets no press while none of its screens is on.
  Previews never get presses. The owner can try a button with "Test the button" in your card.
- `python -m bongo preview my_module --reading temperature=19.5` previews with other values (the rest stay samples).
  A preview gives every kind, even one your manifest doesn't ask for (on a Matrix that one is None), so check that
  your manifest lists each kind you read.

## Inputs (`gpio_in`)

From your background task (`start`, `tick`, `press`, `settings_changed`), by the name in your `bongo-module.json`:

```python
from bongo.module import Background, HardwareError   # HardwareError is an OSError

class Door(Background):
    every = 2

    def tick(self, now):
        try:
            for event in self.hw.events("door"):      # edges since the last call, oldest first
                self.report("open" if event["edge"] == "rising" else "shut")
            level = self.hw.value("door")             # 1 (high) or 0 (low), now
        except HardwareError as error:
            self.report(f"Door switch: {error}", ok=False)
```

- An event is `{"edge": "rising" | "falling", "at": a timestamp, as time.time()}`. Edges closer than 5 ms are one
  (debounced). The last **64** per input are kept between your calls; older ones are dropped.
- An input that changes **over 200 times a second** is ignored for 10 seconds: your calls get "too noisy", and your
  card and the Hardware box say so. A floating input (no pull) or a loose wire usually does this.
- Up to 20 requests a second, one at a time. A call from a screen, or from your task's `stop`, gets
  `HardwareError("only from a background task")` (`stop` may make one I2C call: see below). That is a guard-rail,
  not a wall: it lives in your own process, so code could get round it. What is enforced is the Matrix's side: only
  what the owner gave, the limits above, 1 s a call.
- A name your `bongo-module.json` doesn't list, or one the owner hasn't agreed to, gets "refused".
- `error.reason` is a short key: "refused" (not given, or not agreed to), "busy", "timed out", "unavailable", "off",
  "too fast", "too noisy", "paused", "one at a time", "preview" or "screen". `str(error)` is the words, fit for your
  status line ("the bus is busy", "hardware unavailable", "too many requests"...).

## I2C devices (`i2c`): experimental

Raw I2C is **experimental, untested on real hardware**, and the owner is told so at the second tick, in the Hardware
box and in your card. From your background task, by the name in your `bongo-module.json` (MODULES.md has a whole
module for an SCD40):

```python
from bongo.module import Background, HardwareError   # HardwareError is an OSError

class Air(Background):
    every = 5

    def start(self):
        self.co2 = self.hw.i2c("co2")                 # the address the owner chose; nothing is sent yet
        try:
            self.co2.write(bytes([0x21, 0xB1]))       # one transaction: a write
        except HardwareError as error:                # never let start fail: Hardware off, no address picked...
            self.report(f"CO2 sensor: {error}", ok=False)

    def tick(self, now):
        try:
            self.co2.write(bytes([0xEC, 0x05]))       # a command...
            data = self.co2.read(9)                   # ...and its answer, as a second transaction
        except HardwareError as error:                # refused, busy, timed out, no answer, unavailable...
            return self.report(f"CO2 sensor: {error}", ok=False)
        self.report(f"CO2 {int.from_bytes(data[0:2], 'big')} ppm")   # (MODULES.md checks its CRCs too)

    def stop(self):
        try:
            self.co2.write(bytes([0x3F, 0x86]))       # the one I2C call allowed from stop
        except HardwareError:
            pass
```

- Catch `HardwareError` in `start` too. A `start` that raises counts as a crash: your task is tried again only after
  a wait (5 s, then 30 s, then 5 minutes), and Hardware off or no address picked yet would make it fail every time.
- `self.hw.i2c(name)` gives a device with `.write(data)`, `.read(n)` and `.write_read(data, n)`. `data` is `bytes`
  (1 to **32**); `n` is 1 to **64**. Over that: "too big"; anything that isn't bytes or a whole number: "refused".
  `.read` and `.write_read` return exactly `n` bytes.
- Each call is **one transaction** of plain 7-bit messages to your device's own address, built by the Matrix: no
  10-bit addressing, no general call, no other address, no other bus. `write_read` is a write then a read with a
  repeated start, the usual way to ask a chip for a register. A chip that needs time between the command and the
  read (an SCD40 needs 1 ms) takes a `write`, then a `read`.
- The Matrix refuses 0x00-0x07, 0x78-0x7F, 0x68 (the HAT's clock) and any address a kernel driver owns ("UU"),
  whatever your manifest lists.
- **Limits**: 5 transactions a second ("too many requests"), one at a time, **1 s** a call ("timed out"), 10 % of
  the bus's time over 10 s ("too many requests") and 25 % for all modules together, the shared sensors' readings
  included ("the bus is busy"). The shared sensors always go first: while they are being read, your call waits for
  them, within its 1 s. The box and your card say "waiting its turn" while your requests are turned away to share.
- The 10 % and the 25 % are checked before each call, not reserved for it, so a call that runs long can take a module
  past its share. A device whose every call takes nearly the whole 1 s could get about 18 % of the bus. Keep your
  transactions short.
- "no answer": nothing acknowledged at the address (unplugged, the wrong address, or a chip that is busy measuring
  and doesn't answer until it is done: read your datasheet's timings and wait in a later tick, not in a loop).
- **A device that keeps the bus busy**: a call that times out holds the bus for everyone, and the Matrix may stop
  and restart its I2C worker ("the bus is busy" for a few seconds, for every module). Three time-outs within 10
  minutes and your module's direct access is **paused for 30 minutes**, inputs included ("paused for 30 minutes: it
  kept the bus busy"). Its card and the Hardware box say so.
- **Your own screen freezes** on its last frame while your call waits on the bus (up to 1 s), because your screens
  and your background task share one process. Other modules' screens are never affected.
- **From `stop`, one I2C call** (with the usual 1 s), so you can tell a sensor to stop measuring or sleep: an SCD40
  left measuring, for one, refuses the next "start". A second call gets "one I2C call from stop, at most", and inputs
  aren't read from `stop`. Like the rest of the background-only check, that is a guard-rail in your own process: the
  Matrix's side (only your device, the limits, 1 s a call) is what is enforced. `stop` isn't called after a crash or a
  hang, and when Hardware is switched off the bus is already gone (that call gets "hardware unavailable"). On a
  restart, an update or a reboot it gets through. Don't rely on it: in `start`, bring the chip to a known state
  before you start it again.
- In the box, your device shows "answering" or "not answering" after your last request.
- Previews never talk to the bus: `HardwareError("not on a preview")`. A dashboard preview of an installed module
  shares its live process, so it may draw what your background task really read.
- `error.reason` adds "no answer", "too big" and "stop" to the keys above.

## Trying it without hardware

The fake bus and the fake GPIO chip are the only test rig. Describe them in a JSON file: the format is at the top of
`bongo/hardware/fake.py` (a register map or fixed replies per address, and each pin's level). Its example has `#`
notes, which JSON doesn't allow: leave them out. A sensor of a known kind must answer as its chip does (CRCs, a chip
id), so make it with `fake.sensor(driver, temperature=..., humidity=..., pressure=..., light=...)`. In
`/home/admin/matrix`:

```
./venv/bin/python -c 'import json; from bongo.hardware import fake; json.dump({"i2c": {"0x44": fake.sensor("sht3x", temperature=19.5, humidity=60), "0x48": {"regs": {"0x00": 25}}}, "gpio": {"values": {"19": 0}}}, open("fake.json", "w"))'
```

That is an SHT3x at 0x44 reading 19.5 °C and 60 %, a register chip at 0x48 (register 0 holds 25) and GPIO 19 held
low. Then:

- `./venv/bin/python -m bongo hardware selftest --fake fake.json` shows what the Matrix makes of it (the helper, the
  scan, read timings). With `--fake` it runs whatever the Hardware switch says, and never touches the real bus or
  pins.
- `BONGO_HARDWARE_FAKE=fake.json` makes the display use it in place of the real bus and pins, with Hardware switched
  on in Settings > Device. Set the sensor up in the Hardware box as you would a real one. The log says when the fake
  is in use. If the file can't be read or isn't a fake the Matrix understands, the helper doesn't start ("the fake
  bus file couldn't be read"): it never falls back to the real bus.
- A fake pin stays at the level the file gives it. Under the display nothing changes it, so no edges and no button
  presses come; only the tests make edges (`FakeChip.inject`).

## Flicker: nobody has measured it

The effect of extra hardware on the panel has not been measured. If you are the first to wire something up:

1. Watch the panel for shimmer, uneven brightness, or a stutter every second or on a button press.
2. Switch Hardware off in Settings > Device and compare.
3. Run `bongo hardware selftest` for a report: the pin rules, I2C, the devices found, read timings while the panel
   plays, and the helper's CPU and memory. On a Matrix, run it with the display playing:
   `sudo ./venv/bin/python -m bongo hardware selftest` in `/home/admin/matrix` (with Docker:
   `sudo docker compose exec matrix python -m bongo hardware selftest`).
4. The report is printed, not kept in the logs: copy what it prints and send it to the project's GitHub issues,
   with the file from **Logs > Download logs** and a note of what you wired.
