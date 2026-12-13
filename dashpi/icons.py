"""Vector icons drawn with Pillow primitives: crisp on a 1-bit panel at any size, no font or asset files.

Every icon draws only in `c`, never in the background colour, so the same shapes also serve as
alpha masks for the web app (/icon/<name>.png).
"""

import io
from functools import lru_cache

from PIL import Image, ImageDraw


def _w(s: float) -> int:
    return max(1, round(s / 9))


def temp(d, x, y, s, c):
    w = _w(s)
    d.rounded_rectangle((x + s * 0.36, y + s * 0.03, x + s * 0.64, y + s * 0.7), radius=s * 0.14, outline=c, width=w)
    d.ellipse((x + s * 0.25, y + s * 0.56, x + s * 0.75, y + s * 0.99), fill=c)
    d.line((x + s * 0.5, y + s * 0.28, x + s * 0.5, y + s * 0.7), fill=c, width=max(1, round(s * 0.12)))
    for ty in (0.14, 0.28, 0.42):
        d.line((x + s * 0.72, y + s * ty, x + s * 0.88, y + s * ty), fill=c, width=max(1, w // 2 + 1))


def battery(d, x, y, s, c):
    w = _w(s)
    d.rectangle((x + s * 0.04, y + s * 0.27, x + s * 0.96, y + s * 0.9), outline=c, width=w)
    d.rectangle((x + s * 0.16, y + s * 0.13, x + s * 0.36, y + s * 0.27), fill=c)
    d.rectangle((x + s * 0.64, y + s * 0.13, x + s * 0.84, y + s * 0.27), fill=c)
    d.line((x + s * 0.18, y + s * 0.58, x + s * 0.4, y + s * 0.58), fill=c, width=w)
    d.line((x + s * 0.6, y + s * 0.58, x + s * 0.82, y + s * 0.58), fill=c, width=w)
    d.line((x + s * 0.71, y + s * 0.47, x + s * 0.71, y + s * 0.69), fill=c, width=w)


def dpf(d, x, y, s, c):
    """Filter can with soot dots and exhaust stubs."""
    w = _w(s)
    d.line((x, y + s * 0.5, x + s * 0.14, y + s * 0.5), fill=c, width=w + 1)
    d.line((x + s * 0.86, y + s * 0.5, x + s, y + s * 0.5), fill=c, width=w + 1)
    d.rounded_rectangle((x + s * 0.12, y + s * 0.16, x + s * 0.88, y + s * 0.84), radius=s * 0.16, outline=c, width=w)
    r = s * 0.075
    for cx in (0.34, 0.5, 0.66):
        for cy in (0.38, 0.62):
            d.ellipse((x + s * cx - r, y + s * cy - r, x + s * cx + r, y + s * cy + r), fill=c)


def flame(d, x, y, s, c):
    pts = [(0.5, 0.02), (0.68, 0.26), (0.84, 0.5), (0.86, 0.7), (0.74, 0.9), (0.5, 0.99), (0.26, 0.9),
           (0.14, 0.7), (0.18, 0.46), (0.3, 0.3), (0.36, 0.5), (0.44, 0.34)]
    d.polygon([(x + px * s, y + py * s) for px, py in pts], fill=c)


def gauge(d, x, y, s, c):
    w = _w(s)
    d.arc((x + s * 0.04, y + s * 0.14, x + s * 0.96, y + s * 1.06), 180, 360, fill=c, width=w)
    d.line((x + s * 0.5, y + s * 0.6, x + s * 0.8, y + s * 0.3), fill=c, width=w + 1)
    r = s * 0.1
    d.ellipse((x + s * 0.5 - r, y + s * 0.6 - r, x + s * 0.5 + r, y + s * 0.6 + r), fill=c)
    d.line((x + s * 0.04, y + s * 0.88, x + s * 0.96, y + s * 0.88), fill=c, width=w)


def oil(d, x, y, s, c):
    d.polygon([(x + s * 0.5, y + s * 0.02), (x + s * 0.22, y + s * 0.6), (x + s * 0.78, y + s * 0.6)], fill=c)
    d.ellipse((x + s * 0.21, y + s * 0.4, x + s * 0.79, y + s * 0.98), fill=c)


def link(d, x, y, s, c):
    """Bluetooth rune."""
    w = _w(s) + 1
    P = lambda px, py: (x + px * s, y + py * s)  # noqa: E731
    d.line([P(0.24, 0.28), P(0.74, 0.7), P(0.5, 0.92), P(0.5, 0.08), P(0.74, 0.3), P(0.24, 0.72)], fill=c, width=w, joint="curve")


def warn(d, x, y, s, c):
    w = _w(s)
    P = lambda px, py: (x + px * s, y + py * s)  # noqa: E731
    d.line([P(0.5, 0.06), P(0.97, 0.92), P(0.03, 0.92), P(0.5, 0.06)], fill=c, width=w, joint="curve")
    d.line((*P(0.5, 0.36), *P(0.5, 0.64)), fill=c, width=w + 1)
    r = s * 0.07
    d.ellipse((x + s * 0.5 - r, y + s * 0.78 - r, x + s * 0.5 + r, y + s * 0.78 + r), fill=c)


def engine(d, x, y, s, c):
    w = _w(s)
    d.rectangle((x + s * 0.24, y + s * 0.34, x + s * 0.8, y + s * 0.82), outline=c, width=w)
    d.rectangle((x + s * 0.36, y + s * 0.18, x + s * 0.62, y + s * 0.34), fill=c)
    d.line((x + s * 0.06, y + s * 0.44, x + s * 0.06, y + s * 0.72), fill=c, width=w)
    d.line((x + s * 0.06, y + s * 0.58, x + s * 0.24, y + s * 0.58), fill=c, width=w)
    d.rectangle((x + s * 0.8, y + s * 0.46, x + s * 0.96, y + s * 0.7), fill=c)


def road(d, x, y, s, c):
    w = _w(s)
    d.line((x + s * 0.08, y + s * 0.96, x + s * 0.36, y + s * 0.04), fill=c, width=w)
    d.line((x + s * 0.92, y + s * 0.96, x + s * 0.64, y + s * 0.04), fill=c, width=w)
    for y0, y1 in ((0.06, 0.24), (0.4, 0.58), (0.74, 0.94)):
        d.line((x + s * 0.5, y + s * y0, x + s * 0.5, y + s * y1), fill=c, width=w)


def air(d, x, y, s, c):
    """Boost / pressure: three wind strokes."""
    w = _w(s) + 1
    for yy, x1 in ((0.28, 0.72), (0.52, 0.92), (0.76, 0.6)):
        d.line((x + s * 0.06, y + s * yy, x + s * x1, y + s * yy), fill=c, width=w)
    d.arc((x + s * 0.6, y + s * 0.1, x + s * 0.84, y + s * 0.34), 180, 90, fill=c, width=w - 1)


ICONS = {
    "temp": temp, "battery": battery, "dpf": dpf, "flame": flame, "gauge": gauge, "oil": oil,
    "link": link, "warn": warn, "engine": engine, "road": road, "air": air,
}


def draw_icon(d: ImageDraw.ImageDraw, name: str, x: float, y: float, s: float, fill: int) -> None:
    fn = ICONS.get(name)
    if fn:
        fn(d, x, y, s, fill)


@lru_cache(maxsize=None)
def icon_png(name: str, px: int = 64) -> bytes:
    """Antialiased alpha mask for the web app (drawn 4x, downsampled)."""
    big = Image.new("L", (px * 4, px * 4), 0)
    draw_icon(ImageDraw.Draw(big), name, px * 0.2, px * 0.2, px * 3.6, 255)
    alpha = big.resize((px, px), Image.LANCZOS)
    img = Image.merge("LA", (Image.new("L", (px, px), 0), alpha))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
