# Extra hardware for modules (draft, experimental)

> **Draft, for the hardware build (design: hardware-scoping.md, step 5).** Nothing here has been tested on a real
> Pi with a sensor or a button wired up. Everything it describes is built: the hardware helper, the readers and
> `bongo hardware selftest` (step 7), the drivers and buttons (step 8), and direct access to inputs (step 9a) and to
> I2C devices (step 9b), all checked only on the fake bus and chip. The worked examples (room temperature; an SCD40
> CO2 sensor) come in step 10, in MODULES.md.

## What it is

A Matrix can offer sensors, buttons and other devices wired to its Pi to **imported modules**. Bongo itself does
nothing with them: a part you wire up does nothing until a module uses it.

- It is **off by default**: Settings > Device > Hardware, labelled "Experimental, untested on real hardware". Off,
  nothing runs: no helper, no device reader, nothing scanned.
- A module asks for hardware in its `bongo-module.json` under `"abilities": {"hardware": ...}`, with `"api": 3`
  (see MODULES.md, "An older Matrix"). An older Matrix refuses it at the import review.
- **Known kinds**: readings (temperature, humidity, pressure, light) from sensors the owner sets up once and shares,
  and buttons (short presses), each button given to one module.
- **Direct access** (experimental): `gpio_in` (a switch's edges) and `i2c` (one device, at the addresses you list).
  It needs `"background": true`, and the owner must tick a **second tick** at import ("Let it talk to these devices
  directly"). Each pin and address belongs to one module. A module never sees a bus, an address or a pin: only its
  own names ("co2", "door"). The owner gives each one a pin or an address in the module's card.

## Wiring: be careful

- 3.3 V only into a pin, never 5 V. At most 16 mA per pin, 50 mA for all pins together.
- A series resistor of about 1 kΩ on input lines. Short wires, kept away from the panel's ribbon cable.
- Power off while wiring. Expect read glitches when a shared supply dips.
- Never PWM, tones, NeoPixels, 5 V logic, software I2C or `pigpio`. There is no GPIO output at all.
- On the Adafruit HAT and Bonnet, only **GPIO 19 (header pin 35) and GPIO 25 (header pin 22)** are free inputs;
  GPIO 7-11 are to be offered too once the Matrix checks that SPI is off (step 7: not yet). Every other pin belongs
  to the panel, the GPIO4-GPIO18 jumper, the HAT's ID chip, I2C or the UART. Another panel wiring gets no GPIO at
  all; I2C still works.
- I2C is bus 1 (SDA header pin 3, SCL pin 5) at the Pi's default 100 kHz. 0x68 is the HAT's clock, and 0x00-0x07
  and 0x78-0x7F are reserved by the I2C standard: none of them is ever offered. The owner switches I2C on with
  `sudo raspi-config` (Interface Options, I2C).

## Things to know as an author

- **Clock stretching is unreliable on the Pi** *(unverified on hardware)*: use your chip's no-stretch commands where
  it has them (SHT3x has them).
- **Direct access is for your background task only.** Each call can hold the bus for up to 1 s. While your tick
  waits on the bus, **your own screen freezes on its last frame**, because your screens and your background task
  share one process. Other modules' screens are never affected.
- **Limits** (v1, tuned later from real reports): 32-byte writes, 64-byte reads, 5 transactions a second, one
  request at a time, 10 % of bus time over 10 s (25 % for all modules together). A module that keeps wedging the
  bus loses direct access for 30 minutes, inputs included, and its card says so.
- **Risky addresses** are allowed with a warning the owner sees: EEPROMs at 0x50-0x57 ("It can overwrite the data
  stored on this chip") and 0x36, 0x6A and 0x6B, which are often power or charging chips. They are never suggested
  as defaults. Say in your description why you need one.
- **What you can break.** Your module can change its own device's settings, wear out its stored settings, move it to
  another address or leave it stuck until a power cycle. Some of that can be permanent: overwritten EEPROM data,
  one-time-programmable bits, lost calibration. The owner is told this at the second tick.
- **Previews.** The import's try-out gets sample readings (21.5 °C, 45 %, 1013 hPa, 300 lx) and no direct access
  (`HardwareError("not on a preview")`). A dashboard preview of an installed module shares its live process, so it
  may show what your background task really read.
- **Hardware off.** Your module still installs and runs; its direct access gets `HardwareError("hardware is off")`.
  Switching Hardware on or off restarts your module's process (your background task's `stop`, then `start` again).

## Inputs (`gpio_in`, step 9a)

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
- A name that isn't one your `bongo-module.json` could list (lower case, up to 32 characters) gets "refused".
- `error.reason` is a short key: "refused" (not given, or not agreed to), "busy", "timed out", "unavailable", "off",
  "too fast", "too noisy", "paused", "one at a time", "preview" or "screen".

## I2C devices (`i2c`, step 9b): experimental

Raw I2C is **experimental, untested on real hardware**, and the owner is told so at the second tick, in the Hardware
box and in your card. From your background task, by the name in your `bongo-module.json`:

```python
from bongo.module import Background, HardwareError   # HardwareError is an OSError

class Air(Background):
    every = 5

    def start(self):
        self.co2 = self.hw.i2c("co2")                 # the address the owner chose; nothing is asked yet
        self.co2.write(bytes([0x21, 0xB1]))           # one transaction: write

    def tick(self, now):
        try:
            data = self.co2.write_read(bytes([0xEC, 0x05]), 9)   # write, then read 9 bytes, as one transaction
        except HardwareError as error:                # refused, busy, timed out, no answer, unavailable...
            return self.report(f"CO2 sensor: {error}", ok=False)

    def stop(self):
        try:
            self.co2.write(bytes([0x3F, 0x86]))       # the one I2C call allowed from stop
        except HardwareError:
            pass
```

- `self.hw.i2c(name)` gives a device with `.write(data)`, `.read(n)` and `.write_read(data, n)`. `data` is `bytes`
  (1 to **32**); `n` is 1 to **64**. Over that: "too big"; anything that isn't bytes or a whole number: "refused".
  `.read` and `.write_read` return exactly `n` bytes.
- Each call is **one transaction** of plain 7-bit messages to your device's own address, built by the Matrix: no
  10-bit addressing, no general call, no other address, no other bus. `write_read` is a write then a read with a
  repeated start, the usual way to ask a chip for a register or a command's answer.
- The Matrix refuses 0x00-0x07, 0x78-0x7F, 0x68 (the HAT's clock) and any address a kernel driver owns ("UU"),
  whatever your manifest lists.
- **Limits**: 5 transactions a second ("too many requests"), one at a time, **1 s** a call ("timed out"), 10 % of
  the bus's time over 10 s ("too many requests") and 25 % for all modules together, the shared sensors' readings
  included ("the bus is busy"). The shared sensors always go first: while they are being read, your call waits for
  them, within its 1 s. The box and your card say "waiting its turn" while your requests are turned away to share.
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
  hang, and when Hardware is switched off the bus is already gone (that call gets "hardware unavailable"), so don't
  rely on it: send your "start" again in `start` and handle the answer you get.
- In the box, your device shows "answering" or "not answering" after your last request.
- Previews never talk to the bus: `HardwareError("not on a preview")`. A dashboard preview of an installed module
  shares its live process, so it may draw what your background task really read.
- `error.reason` adds "no answer", "too big" and "stop" to the keys above.

## Flicker: nobody has measured it

The effect of extra hardware on the panel has not been measured. If you are the first to wire something up:

1. Watch the panel for shimmer, uneven brightness, or a stutter every second or on a button press.
2. Switch Hardware off in Settings > Device and compare.
3. Run `bongo hardware selftest` (once it exists) for a report: the pin rules, I2C, the devices found, read timings
   while the panel plays, and the helper's CPU and memory.
4. Send that report with **Logs > Download logs** to the project's GitHub issues, with a note of what you wired.
