# Extra hardware for modules (draft, experimental)

> **Draft, for the hardware build (design: hardware-scoping.md, step 5).** Nothing here has been tested on a real
> Pi with a sensor or a button wired up. Parts of it describe what later steps build: the hardware helper, the
> readers and `bongo hardware selftest` (step 7), the drivers and buttons (step 8) and direct access (steps 9a and
> 9b). Until those are in, a module can ask for hardware and be given pins and addresses, but it gets no readings,
> presses or devices. The worked examples (room temperature; an SCD40 CO2 sensor) come in step 10, in MODULES.md.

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
  `HardwareError("only from a background task")`. That is a guard-rail, not a wall: it lives in your own process, so
  code could get round it. What is enforced is the Matrix's side: only what the owner gave, the limits above, 1 s a call.
- A name that isn't one your `bongo-module.json` could list (lower case, up to 32 characters) gets "refused".
- `error.reason` is a short key: "refused" (not given, or not agreed to), "busy", "timed out", "unavailable", "off",
  "too fast", "too noisy", "paused", "one at a time", "preview" or "screen".

## Flicker: nobody has measured it

The effect of extra hardware on the panel has not been measured. If you are the first to wire something up:

1. Watch the panel for shimmer, uneven brightness, or a stutter every second or on a button press.
2. Switch Hardware off in Settings > Device and compare.
3. Run `bongo hardware selftest` (once it exists) for a report: the pin rules, I2C, the devices found, read timings
   while the panel plays, and the helper's CPU and memory.
4. Send that report with **Logs > Download logs** to the project's GitHub issues, with a note of what you wired.
