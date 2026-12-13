"""The Pi's onboard green LED (ACT) as a tiny status light, driven through sysfs.

Modes (config led.mode):
  sd     - leave it to the kernel (SD card activity); we never touch the files
  off    - dark, for a clean dashboard at night
  on     - solid
  status - reflects what the display knows: solid when live, fast blink during a
           regeneration, slow blink while searching or connecting, dark when offline

Blinking is done in-process (the main loop already runs at 10 Hz), because the kernel
timer trigger creates its delay files only after activation, which a udev chmod rule
cannot cover. Writes happen only on change. Everything is a no-op when the sysfs LED
is missing or not writable (development machines, manual installs without the udev
rule from the README) - the LED is a nicety, never a reason to crash.
"""

import logging
from pathlib import Path

log = logging.getLogger(__name__)

# blink periods in seconds, per half-phase
SLOW_HALF_S = 0.5
FAST_HALF_S = 0.15


class Led:
    def __init__(self, root: str = "/sys/class/leds", names=("ACT", "led0")):
        self.dir: Path | None = None
        for name in names:
            d = Path(root) / name
            if (d / "brightness").exists():
                self.dir = d
                break
        self.mode = "sd"
        self.state = "off"  # symbolic state for status mode: off | solid | slow | fast
        self._applied: int | None = None
        self._trigger_freed = False
        self._touched = False
        self._warned = False

    def _write(self, name: str, value: str) -> bool:
        try:
            (self.dir / name).write_text(value)
            return True
        except OSError as e:
            if not self._warned:
                log.info("onboard LED not writable (%s); led.mode stays cosmetic-only. "
                         "Manual installs need the udev rule from the README", e)
                self._warned = True
            return False

    def _brightness(self, on: bool) -> None:
        want = 1 if on else 0
        if want == self._applied:
            return
        if self._write("brightness", str(want)):
            self._applied = want

    def _free_from_trigger(self) -> None:
        """Manual brightness only works once the kernel trigger (mmc0) is released."""
        if self.dir and not self._trigger_freed:
            if self._write("trigger", "none"):
                self._trigger_freed = True
                self._touched = True
                self._applied = None  # writing trigger resets hardware brightness

    def set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        self.mode = mode
        if mode == "sd":
            if self._touched and self.dir:
                self._write("trigger", "mmc0")
                self._touched = False
                self._trigger_freed = False
                self._applied = None
        else:
            self._free_from_trigger()

    def tick(self, now: float) -> None:
        if not self.dir or self.mode == "sd":
            return
        self._free_from_trigger()
        if self.mode == "off":
            self._brightness(False)
        elif self.mode == "on":
            self._brightness(True)
        elif self.state == "solid":
            self._brightness(True)
        elif self.state == "off":
            self._brightness(False)
        else:
            half = FAST_HALF_S if self.state == "fast" else SLOW_HALF_S
            self._brightness(int(now / half) % 2 == 0)

    def close(self) -> None:
        """Hand the LED back to the kernel on exit, so shutdown looks normal."""
        if self.dir and self._touched:
            self._write("trigger", "mmc0")
            self._touched = False
            self._trigger_freed = False
            self._applied = None


def state_for(status: str, regen: bool) -> str:
    """Map the display state onto the symbolic LED state for status mode."""
    if status in ("LIVE", "SIM"):
        return "fast" if regen else "solid"
    if status in ("SEARCHING", "WAIT"):
        return "slow"
    return "off"  # NO LINK, ECU OFF
