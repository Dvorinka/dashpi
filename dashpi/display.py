"""Display backends: Waveshare e-paper on the Pi, PNG file on a desktop."""

import importlib
import logging
import pkgutil
import sys
import time

from PIL import Image

log = logging.getLogger(__name__)

_TRANSPOSE = {
    90: Image.Transpose.ROTATE_90,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_270,
}


class _FastEpd2in13V4:
    """Direct spidev + lgpio driver for Waveshare 2.13" V4 (SSD1680), skipping gpiozero's ~4s import."""

    width = 122
    height = 250
    _RST, _DC, _BUSY, _PWR = 17, 25, 24, 18

    def __init__(self, spidev_mod, lgpio_mod):
        self._spidev_mod = spidev_mod
        self._lgpio = lgpio_mod
        self._spi = None
        self._chip = None

    def _open_hw(self) -> None:
        if self._chip is not None:
            return
        lg = self._lgpio
        chip = lg.gpiochip_open(0)
        try:
            lg.gpio_claim_output(chip, self._RST, 0)
            lg.gpio_claim_output(chip, self._DC, 0)
            lg.gpio_claim_output(chip, self._PWR, 1)
            lg.gpio_claim_input(chip, self._BUSY, getattr(lg, "SET_PULL_NONE", 0))
            spi = self._spidev_mod.SpiDev()
            spi.open(0, 0)
            spi.max_speed_hz = 8_000_000
            spi.mode = 0b00
        except Exception:
            lg.gpiochip_close(chip)
            raise
        self._chip = chip
        self._spi = spi

    def _w(self, pin: int, val: int) -> None:
        self._lgpio.gpio_write(self._chip, pin, val)

    def _cmd(self, c: int) -> None:
        self._w(self._DC, 0)
        self._spi.writebytes([c])

    def _data(self, *vals: int) -> None:
        self._w(self._DC, 1)
        self._spi.writebytes(list(vals))

    def _data2(self, buf) -> None:
        self._w(self._DC, 1)
        self._spi.writebytes2(buf)

    def _wait_busy(self) -> None:
        deadline = time.monotonic() + 10.0
        while self._lgpio.gpio_read(self._chip, self._BUSY) == 1:
            if time.monotonic() >= deadline:
                raise TimeoutError("e-paper busy pin stayed high for 10s")
            time.sleep(0.01)

    def _window(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self._cmd(0x44)
        self._data((x0 >> 3) & 0xFF, (x1 >> 3) & 0xFF)
        self._cmd(0x45)
        self._data(y0 & 0xFF, (y0 >> 8) & 0xFF, y1 & 0xFF, (y1 >> 8) & 0xFF)

    def _cursor(self, x: int, y: int) -> None:
        self._cmd(0x4E)
        self._data(x & 0xFF)
        self._cmd(0x4F)
        self._data(y & 0xFF, (y >> 8) & 0xFF)

    def init(self) -> int:
        self._open_hw()
        self._w(self._PWR, 1)
        self._w(self._RST, 1)
        time.sleep(0.02)
        self._w(self._RST, 0)
        time.sleep(0.002)
        self._w(self._RST, 1)
        time.sleep(0.02)
        self._wait_busy()
        self._cmd(0x12)  # SWRESET
        self._wait_busy()
        self._cmd(0x01)  # Driver output control
        self._data(0xF9, 0x00, 0x00)
        self._cmd(0x11)  # Data entry mode
        self._data(0x03)
        self._window(0, 0, self.width - 1, self.height - 1)
        self._cursor(0, 0)
        self._cmd(0x3C)
        self._data(0x05)
        self._cmd(0x21)
        self._data(0x00, 0x80)
        self._cmd(0x18)
        self._data(0x80)
        self._wait_busy()
        return 0

    def getbuffer(self, img: Image.Image) -> bytearray:
        imw, imh = img.size
        if (imw, imh) == (self.width, self.height):
            if img.mode != "1":
                img = img.convert("1")
        elif (imw, imh) == (self.height, self.width):
            img = img.transpose(Image.Transpose.ROTATE_90)
            if img.mode != "1":
                img = img.convert("1")
        else:
            return bytearray(b"\x00" * ((self.width // 8) * self.height))
        return bytearray(img.tobytes("raw"))

    def displayPartBaseImage(self, buf) -> None:  # noqa: N802 - Waveshare API
        self._cmd(0x24)
        self._data2(buf)
        self._cmd(0x26)
        self._data2(buf)
        self._cmd(0x22)
        self._data(0xF7)
        self._cmd(0x20)
        self._wait_busy()

    def displayPartial(self, buf) -> None:  # noqa: N802 - Waveshare API
        self._w(self._RST, 0)
        time.sleep(0.001)
        self._w(self._RST, 1)
        self._cmd(0x3C)
        self._data(0x80)
        self._cmd(0x01)
        self._data(0xF9, 0x00, 0x00)
        self._cmd(0x11)
        self._data(0x03)
        self._window(0, 0, self.width - 1, self.height - 1)
        self._cursor(0, 0)
        self._cmd(0x24)
        self._data2(buf)
        self._cmd(0x22)
        self._data(0xFF)
        self._cmd(0x20)
        self._wait_busy()

    def sleep(self) -> None:
        if self._chip is None:
            return
        try:
            self._cmd(0x10)
            self._data(0x01)
            time.sleep(0.05)
            self._w(self._RST, 0)
            self._w(self._DC, 0)
            self._w(self._PWR, 0)
        finally:
            try:
                self._spi.close()
            finally:
                self._lgpio.gpiochip_close(self._chip)
                self._spi = None
                self._chip = None


def epd_modules() -> list[str]:
    """Driver modules inside the installed waveshare_epd package, for error messages."""
    try:
        import waveshare_epd
    except ImportError:
        return []
    return sorted(m.name for m in pkgutil.iter_modules(waveshare_epd.__path__) if m.name.startswith("epd"))


class PngDisplay:
    """Writes each frame to a PNG (scaled up so it is readable on a monitor)."""

    def __init__(self, path: str, size: tuple[int, int], zoom: int = 3, rotate: int = 0):
        self.path, self._base_size, self.zoom, self.rotate = path, size, zoom, rotate

    @property
    def size(self) -> tuple[int, int]:
        w, h = self._base_size
        return (min(w, h), max(w, h)) if self.rotate in (90, 270) else (max(w, h), min(w, h))

    def show(self, img: Image.Image, full: bool = False) -> None:
        img.resize((img.width * self.zoom, img.height * self.zoom), Image.NEAREST).save(self.path)

    def close(self) -> None:
        pass


class EpdDisplay:
    """Partial refresh for changed frames. A full refresh clears ghosting: every `full_every`
    updates, every `full_s` seconds, and whenever the caller asks (screen change)."""

    def __init__(self, module: str, full_every: int = 60, full_s: float = 600, rotate: int = 0):
        if rotate not in (0, 90, 180, 270):
            raise ValueError("display.rotate must be 0, 90, 180 or 270")
        self.full_every, self.full_s, self.rotate = max(1, full_every), full_s, rotate
        self.count, self.last_full = 0, 0.0
        self.epd = None
        if module == "epd2in13_V4" and "waveshare_epd.epd2in13_V4" not in sys.modules:
            try:
                import lgpio
                import spidev

                self.epd = _FastEpd2in13V4(spidev, lgpio)
                self._init_with_retry()
            except Exception as e:  # noqa: BLE001 - fall back to upstream waveshare_epd if direct init fails
                log.debug("fast epd2in13_V4 unavailable (%s); using waveshare_epd", e)
                if self.epd is not None:
                    try:
                        self.epd.sleep()
                    except Exception:  # noqa: BLE001
                        pass
                self.epd = None
        if self.epd is None:
            try:
                mod = importlib.import_module(f"waveshare_epd.{module}")
            except ImportError as e:
                have = ", ".join(epd_modules()) or "none - the waveshare_epd package is not installed"
                raise ImportError(
                    f"no e-paper driver {module!r}. Check the label on the panel and set display.epd_module "
                    f"to one of: {have}") from e
            self.epd = mod.EPD()
            self._init_with_retry()
        self._inited = True
        self._panel = (self.epd.width, self.epd.height)
        self.base = getattr(self.epd, "displayPartBaseImage", None) or getattr(self.epd, "display_Base", None)
        self.partial = self.base is not None and hasattr(self.epd, "displayPartial")
        log.info("EpdDisplay %s ready: panel=%s size=%s rotate=%d partial=%s fast=%s",
                 module, self._panel, self.size, self.rotate, self.partial, isinstance(self.epd, _FastEpd2in13V4))
        if not self.partial:
            log.warning("%s has no partial refresh; every update is a full (slow, flashing) refresh", module)

    def _init_with_retry(self) -> None:
        deadline = time.monotonic() + 3.0
        while True:
            try:
                self._init()
                return
            except Exception as e:
                transient = isinstance(e, (FileNotFoundError, PermissionError)) or "can not open gpiochip" in str(e).lower()
                if not transient or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    @property
    def size(self) -> tuple[int, int]:
        # Drivers describe the panel in portrait; the layout is landscape by default.
        # 90/270 swap the canvas into portrait, so the layout reflows before the image is rotated.
        w, h = self._panel
        return (min(w, h), max(w, h)) if self.rotate in (90, 270) else (max(w, h), min(w, h))

    def _init(self) -> None:
        try:
            self.epd.init()
        except TypeError:  # older drivers (e.g. epd2in13_V2) take a mode argument
            self.epd.init(self.epd.FULL_UPDATE)

    def show(self, img: Image.Image, full: bool = False) -> None:
        # Drivers accept native (epd.width, epd.height) unmodified, and auto-rotate +90 if swapped.
        # Rotate explicitly to native dims so 0/90/180/270 step cleanly by 90 deg with zero double-rotation.
        rot = (self.rotate + (90 if self.epd.width < self.epd.height else 0)) % 360
        if rot in _TRANSPOSE:
            img = img.transpose(_TRANSPOSE[rot])
        buf = self.epd.getbuffer(img)
        now = time.monotonic()
        if not self.partial:
            self.epd.display(buf)
        elif full or self.count % self.full_every == 0 or now - self.last_full > self.full_s:
            if not self._inited:
                self._init()
            self.base(buf)  # full refresh that also becomes the reference for later partials
            self._inited = False
            self.count, self.last_full = 0, now
        else:
            self.epd.displayPartial(buf)
        self.count += 1

    def close(self) -> None:
        try:
            self.epd.sleep()  # panel keeps the last image without power; sleeping protects it
        except Exception as e:  # noqa: BLE001 - best effort on shutdown
            log.warning("epd sleep failed: %s", e)
