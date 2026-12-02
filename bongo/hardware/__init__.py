"""Hardware support for imported modules (experimental, untested on real hardware; off by default).

This file stays empty. `rules.py` is pure (no device, no hardware library) and may be imported lazily anywhere.
Everything else here, and smbus/gpiod, is imported only inside code that runs when Settings > Device > Hardware
is on (`config.hardware_enabled`): off means no helper process, no hardware library and no bus scan.
"""
