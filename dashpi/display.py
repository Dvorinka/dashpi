"""Display backends: Waveshare e-paper on the Pi, PNG file on a desktop."""

import importlib
import logging
import pkgutil
import time

from PIL import Image

log = logging.getLogger(__name__)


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
        try:
            mod = importlib.import_module(f"waveshare_epd.{module}")
        except ImportError as e:
            have = ", ".join(epd_modules()) or "none - the waveshare_epd package is not installed"
            raise ImportError(
                f"no e-paper driver {module!r}. Check the label on the panel and set display.epd_module "
                f"to one of: {have}") from e
        self.epd = mod.EPD()
        self.full_every, self.full_s, self.rotate = max(1, full_every), full_s, rotate
        self.count, self.last_full = 0, 0.0
        self._init()
        self.epd.Clear(0xFF)
        self._panel = (self.epd.width, self.epd.height)
        self.base = getattr(self.epd, "displayPartBaseImage", None) or getattr(self.epd, "display_Base", None)
        self.partial = self.base is not None and hasattr(self.epd, "displayPartial")
        log.info("EpdDisplay %s ready: panel=%s size=%s rotate=%d partial=%s",
                 module, self._panel, self.size, self.rotate, self.partial)
        if not self.partial:
            log.warning("%s has no partial refresh; every update is a full (slow, flashing) refresh", module)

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
        if rot:
            img = img.rotate(rot, expand=True)
        buf = self.epd.getbuffer(img)
        now = time.monotonic()
        if not self.partial:
            self.epd.display(buf)
        elif full or self.count % self.full_every == 0 or now - self.last_full > self.full_s:
            self._init()
            self.base(buf)  # full refresh that also becomes the reference for later partials
            self.count, self.last_full = 0, now
        else:
            self.epd.displayPartial(buf)
        self.count += 1

    def close(self) -> None:
        try:
            self.epd.sleep()  # panel keeps the last image without power; sleeping protects it
        except Exception as e:  # noqa: BLE001 - best effort on shutdown
            log.warning("epd sleep failed: %s", e)
