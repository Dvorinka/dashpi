"""Pillow layouts for a small 1-bit e-paper panel. Proportional, so 250x122 and 296x152 both work.

Focus screen (one value, like a dedicated DPF gauge):     Tiles screen (several values):
 ┌──────────────────────────────────┐                     ┌──────────────────────────────────┐
 │          DPF SOOT LOAD           │  title              │ (bt) LIVE              [+] 14.2V │
 │                                  │                     ├─────────────────┬────────────────┤
 │             15.24g               │  big mono value     │ (dpf) SOOT  78% │ (temp) DPF     │
 │ ███████████████████░░░░░░░  76%  │  bar to regen point │     14.0 g      │    412 °C      │
 │ (temp) 412°C   (batt) 14.2V      │  sub values         ├────────┬────────┴───────┬───────┤
 └──────────────────────────────────┘                     │ (t) 88°C│ (gauge) 1850  │  ...  │
 During regen the bottom strip turns black: "REGENERATING".

A value outside warn_above / warn_below is drawn inverted. Offline states get a full-screen card.
"""

from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .icons import draw_icon
from .library import sensor_label, sensor_title

SANS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf")
MONO = ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", "DejaVuSansMono-Bold.ttf")
BLACK, WHITE = 0, 255

TEXT = {
    "en": {
        "regen": "REGENERATING", "regen_bar": "REGEN  KEEP DRIVING", "last": "Last:",
        "NO LINK": ("link", "NO LINK", "Adapter not found, retrying"),
        "ECU OFF": ("engine", "ECU OFF", "Ignition off, adapter idle"),
        "WAIT": ("engine", "CONNECTING", "Waiting for the engine ECU"),
        "SEARCHING": ("link", "SEARCHING", "Looking for an OBD adapter"),
    },
    "cs": {
        "regen": "PROBÍHÁ REGENERACE", "regen_bar": "REGENERACE  NEVYPÍNAT", "last": "Naposledy:",
        "NO LINK": ("link", "BEZ SPOJENÍ", "Adaptér nenalezen, zkouším znovu"),
        "ECU OFF": ("engine", "MOTOR VYPNUT", "Zapalování vypnuto, adaptér čeká"),
        "WAIT": ("engine", "PŘIPOJUJI", "Čekám na řídicí jednotku"),
        "SEARCHING": ("link", "HLEDÁM", "Hledám OBD adaptér"),
    },
}
OFFLINE = ("NO LINK", "ECU OFF", "WAIT", "SEARCHING")


@lru_cache(maxsize=192)
def font(size: int, mono: bool = False) -> ImageFont.FreeTypeFont:
    for path in MONO if mono else SANS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default(size)  # Pillow >= 10.1 ships a scalable fallback


def fit(d: ImageDraw.ImageDraw, text: str, max_w: float, max_h: float, start: int, mono: bool = False):
    """Largest font (<= start px) whose baseline-anchored text fits max_w x max_h."""
    lo, hi = 6, max(6, int(start))
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        f = font(mid, mono)
        left, top, right, _ = d.textbbox((0, 0), text, font=f, anchor="ls")
        if right - left <= max_w and -top <= max_h:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return font(best, mono)


def convert(value: float | None, unit: str, units: dict) -> tuple[float | None, str]:
    if unit == "°C" and units.get("temperature") == "F":
        return (None if value is None else value * 9 / 5 + 32), "°F"
    if unit == "km/h" and units.get("speed") == "mph":
        return (None if value is None else value * 0.621371), "mph"
    return value, unit


def fmt(pid: dict, value: float | None, units: dict) -> tuple[str, str]:
    if pid.get("_unit_override"):  # per-slot unit: show the raw value in that unit, no conversion
        unit = pid.get("unit", "")
    else:
        value, unit = convert(value, pid.get("unit", ""), units)
    return ("--" if value is None else f"{value:.{pid.get('decimals', 0)}f}"), unit


def _slot_pid(slot) -> str:
    return slot["pid"] if isinstance(slot, dict) else slot


def _eff(pid: dict, slot) -> dict:
    """Sensor dict with a slot's display overrides applied (decimals/unit/label/bar/icon)."""
    if not isinstance(slot, dict):
        return pid
    eff = dict(pid)
    if "decimals" in slot:
        eff["decimals"] = slot["decimals"]
    if "unit" in slot:
        eff["_unit_override"] = slot["unit"] != pid.get("unit", "")
        eff["unit"] = slot["unit"]
    if "label" in slot:
        eff["label"] = slot["label"]
        eff["labels"] = {}
    if "icon" in slot:
        eff["icon"] = slot["icon"]
    if "bar" in slot:
        eff["bar"] = slot["bar"]
    return eff


def is_alert(pid: dict, value: float | None) -> bool:
    if value is None:
        return False
    hi, lo = pid.get("warn_above"), pid.get("warn_below")
    return (hi is not None and value > hi) or (lo is not None and value < lo)


def regen_active(values: dict, rule: dict, prev: bool = False) -> bool:
    """Prefer a real regen-status sensor; otherwise infer from DPF temperature (active regen runs ~550-650 °C).

    Temperature inference uses hysteresis: the regen starts at temp_c and is held until the temperature
    drops below temp_off_c (default: 50 °C lower). Without it, a borderline temperature would flap the
    state and split one regen into several. `prev` is the previous inference; callers that only draw a
    single frame can leave it False.
    """
    flag = values.get(rule.get("pid") or "")
    if flag is not None:
        return flag > 0
    temp = values.get(rule.get("temp_pid") or "")
    if temp is None:
        return False
    on = rule.get("temp_c", 500)
    off = rule.get("temp_off_c")
    if off is None or off >= on:
        off = on - 50
    return temp >= (off if prev else on)


def debounce_regen(raw: bool, prev: bool, now: float, changed_at: float) -> bool:
    """Hold a regen-state flip until the raw signal has been stable: 10s to start, 60s to finish.

    Exhaust temperature swings around the thresholds during a real regen (load changes,
    post-injection pulses), which otherwise splits one regen into START/FINISH pairs
    seconds apart. `changed_at` is when `raw` last changed value.
    """
    if raw == prev:
        return prev
    hold = 10.0 if raw else 60.0
    return raw if now - changed_at >= hold else prev


def title_of(screen: dict, pid: dict, lang: str = "en") -> str:
    return (screen.get("title") or sensor_title(pid, lang)).upper()


def _value(d, area, text, unit, fg, start, mono=False, unit_ratio=0.3):
    """Value + smaller unit sharing one baseline, centred in area."""
    x0, y0, x1, y1 = area
    uf = font(max(8, round((y1 - y0) * unit_ratio)), mono)
    uw = d.textlength(unit, font=uf) + 2 if unit else 0
    vf = fit(d, text, x1 - x0 - uw, y1 - y0, start, mono)
    if unit:  # never let the unit dwarf the number in tall narrow areas; refit with the smaller unit
        uf = font(min(uf.size, max(8, round(vf.size * 0.45))), mono)
        uw = d.textlength(unit, font=uf) + 2
        vf = fit(d, text, x1 - x0 - uw, y1 - y0, start, mono)
    vw = d.textlength(text, font=vf)
    x = x0 + (x1 - x0 - vw - uw) / 2
    ascent, descent = vf.getmetrics()
    base = (y0 + y1) / 2 + (ascent - descent) / 2  # vertically centred, not just bottom-aligned
    d.text((x, base), text, font=vf, fill=fg, anchor="ls")
    if unit:
        d.text((x + vw + 2, base), unit, font=uf, fill=fg, anchor="ls")


def _bar(d, box, frac, fg):
    x0, y0, x1, y1 = box
    d.rectangle(box, outline=fg, width=1)
    if frac > 0:
        d.rectangle((x0 + 2, y0 + 2, x0 + 2 + (x1 - x0 - 4) * frac, y1 - 2), fill=fg)
    for q in (0.25, 0.5, 0.75):
        tx = x0 + (x1 - x0) * q
        d.line((tx, y0 - 2, tx, y0), fill=fg)


def _frac(pid, value) -> float:
    return 0.0 if value is None else max(0.0, min(1.0, value / pid["bar_max"]))


# ---------------------------------------------------------------- focus screen


def _fit_sub_fonts(d, items, start_s: int, max_w: float):
    """Shrink sub-strip icon+text size until every cell fits max_w."""
    for s in range(max(8, start_s), 7, -1):
        vf, uf = font(s + 2, True), font(round(s * 0.66), True)
        if all((s + 4 if sp.get("icon") else 0) + d.textlength(t, font=vf) + d.textlength(u, font=uf) <= max_w
               for sp, t, u in items):
            return s, vf, uf
    return 8, font(10, True), font(5, True)


def _focus(d, W, H, snap, cfg, screen, regen, text, lang):
    pids = {p["name"]: p for p in cfg["pids"]}
    units, values = cfg.get("units", {}), snap["values"]
    pid = _eff(pids[_slot_pid(screen["pid"])], screen["pid"])
    v = values.get(pid["name"])
    short = min(W, H)
    pad = max(3, round(short * 0.03))

    # Title row; inverted with a warning icon when the value is out of range
    th = round(short * 0.18)
    alert = is_alert(pid, v)
    fg = WHITE if alert else BLACK
    if alert:
        d.rectangle((0, 0, W - 1, th), fill=BLACK)
        draw_icon(d, "warn", pad, 3, th - 6, WHITE)
    tag = "SIM" if snap["status"] == "SIM" else ""
    tag_w = d.textlength(tag, font=font(round(th * 0.45))) + pad if tag else 0
    title = title_of(screen, pid, lang)
    side = max(tag_w, th if alert else 0)
    tf = fit(d, title, W - 2 * pad - 2 * side, th * 0.62, round(th * 0.7), mono=True)
    d.text((W / 2, th / 2 + 1), title, font=tf, fill=fg, anchor="mm")
    if tag:
        d.text((W - pad, th / 2), tag, font=font(round(th * 0.45)), fill=fg, anchor="rm")

    # Bottom strip: regen notice, or the secondary values
    portrait = H > W
    sub = [_eff(pids[_slot_pid(s)], s) for s in screen.get("sub", [])]
    if portrait and sub and not regen:
        sh = round(H * 0.11) * len(sub)  # one row per value in portrait
    else:
        sh = round(short * 0.25) if (regen or sub) else 0
    if regen:
        d.rectangle((0, H - sh, W - 1, H - 1), fill=BLACK)
        s = sh - 8
        msg = text["regen"]
        mf = fit(d, msg, W - s - 4 * pad, s, s, mono=True)
        total = s + pad + d.textlength(msg, font=mf)
        x = (W - total) / 2
        draw_icon(d, "flame", x, H - sh + 4, s, WHITE)
        d.text((x + s + pad, H - sh / 2), msg, font=mf, fill=WHITE, anchor="lm")
    elif sub and portrait:
        rows = len(sub)
        rh = sh / rows
        items = [(sp, *fmt(sp, values.get(sp["name"]), units)) for sp in sub]
        s, vf, uf = _fit_sub_fonts(d, items, round(rh * 0.62), W - 8)
        for i, (sp, t, u) in enumerate(items):  # one row per value: icon left, value+unit centred
            iw = s + 4 if sp.get("icon") else 0
            w = iw + d.textlength(t, font=vf) + d.textlength(u, font=uf)
            x = (W - w) / 2
            y0 = H - sh + round(i * rh)
            if iw:
                draw_icon(d, sp["icon"], x, y0 + (rh - s) / 2, s, BLACK)
            base = y0 + rh * 0.72
            d.text((x + iw, base), t, font=vf, fill=BLACK, anchor="ls")
            d.text((x + iw + d.textlength(t, font=vf), base), u, font=uf, fill=BLACK, anchor="ls")
        d.line((0, H - sh - 1, W, H - sh - 1), fill=BLACK, width=1)
    elif sub:
        cw = W / len(sub)
        items = [(sp, *fmt(sp, values.get(sp["name"]), units)) for sp in sub]
        s, vf, uf = _fit_sub_fonts(d, items, sh - 8, cw - 4)
        for i, (sp, t, u) in enumerate(items):  # icon + value as one group, centred in its cell
            iw = s + 4 if sp.get("icon") else 0
            w = iw + d.textlength(t, font=vf) + d.textlength(u, font=uf)
            x = i * cw + (cw - w) / 2
            if iw:
                draw_icon(d, sp["icon"], x, H - sh + 5, s, BLACK)
            base = H - sh / 2 + (s + 2) * 0.36
            d.text((x + iw, base), t, font=vf, fill=BLACK, anchor="ls")
            d.text((x + iw + d.textlength(t, font=vf), base), u, font=uf, fill=BLACK, anchor="ls")
        d.line((0, H - sh - 1, W, H - sh - 1), fill=BLACK, width=1)

    # Fill bar toward the regen point
    bottom = H - sh - pad - (2 if sh else 0)
    if pid.get("bar_max") and screen.get("bar", True) and pid.get("bar", True):
        bh = max(7, round(min(W, H) * 0.085))  # smaller dimension: same thickness in any orientation
        frac = _frac(pid, v)
        pct = "--" if v is None else f"{frac * 100:.0f}%"
        pf = font(bh + 3, True)
        pw = d.textlength("100%", font=pf)
        _bar(d, (pad * 3, bottom - bh, W - pad * 3 - pw - 6, bottom), frac, BLACK)
        d.text((W - pad * 3, bottom - bh / 2), pct, font=pf, fill=BLACK, anchor="rm")
        bottom -= bh + 2 * pad + 3  # room for descenders (the "g") above the bar

    t, u = fmt(pid, v, units)
    if portrait and u:
        # narrow width is what strangles the digits: unit goes on its own line underneath
        vh = round((bottom - th - pad) * 0.72)
        _value(d, (pad * 2, th + pad, W - pad * 2, th + pad + vh), t, "", BLACK,
               round(vh * 1.2), mono=True)
        uh = bottom - (th + pad + vh) - pad
        uf = fit(d, u, W * 0.5, uh, round(uh * 0.9), mono=True)
        ascent, descent = uf.getmetrics()
        d.text((W / 2, th + pad + vh + uh / 2 + (ascent - descent) / 2), u, font=uf, fill=BLACK, anchor="ms")
    else:
        area = (pad * 6, th + pad, W - pad * 6, bottom)
        _value(d, area, t, u, BLACK, round((bottom - th) * 1.1), mono=True, unit_ratio=0.4)


# ---------------------------------------------------------------- tiles screen


def _hero(d, box, pid, value, units, lang, show_label=True, show_bar=True):
    x0, y0, x1, y1 = box
    h = y1 - y0
    alert = is_alert(pid, value)
    fg = WHITE if alert else BLACK
    if alert:
        d.rectangle(box, fill=BLACK)
    pad = max(3, round(h * 0.07))
    lab = max(9, round(h * 0.19)) if show_label else 0
    if show_label:
        lx = x0 + pad + 1
        if pid.get("icon"):
            draw_icon(d, pid["icon"], lx, y0 + pad, lab, fg)
            lx += lab + 3
        d.text((lx, y0 + pad + lab / 2), sensor_label(pid, lang).upper(), font=font(lab), fill=fg, anchor="lm")
    bottom = y1 - pad
    if pid.get("bar_max") and show_bar and pid.get("bar", True):
        bh = max(6, round(h * 0.13))
        frac = _frac(pid, value)
        d.text((x1 - pad - 1, y0 + pad + lab / 2), "--" if value is None else f"{frac * 100:.0f}%",
               font=font(lab), fill=fg, anchor="rm")
        _bar(d, (x0 + pad + 2, bottom - bh, x1 - pad - 2, bottom), frac, fg)
        bottom -= bh + pad
    t, u = fmt(pid, value, units)
    area = (x0 + 2 * pad, y0 + pad + lab + pad, x1 - 2 * pad, bottom)
    _value(d, area, t, u, fg, start=round((area[3] - area[1]) * 1.35))


def _compact(d, box, pid, value, units, lang, show_label=True, show_bar=True):
    """Bottom-row cell: a tiny icon+unit annotation on top, the number alone below.

    Horizontal icon+number+unit layouts strangle the digits in narrow cells ("11.0 min"
    ended up at 9px). Stacking them means the number is fitted against the full cell
    width, which roughly doubles its size in crowded rows.
    """
    x0, y0, x1, y1 = box
    h = y1 - y0
    w = x1 - x0
    alert = is_alert(pid, value)
    fg = WHITE if alert else BLACK
    if alert:
        d.rectangle(box, fill=BLACK)
    pad = max(2, round(h * 0.08))
    ah = round(h * 0.3) if show_label else 2  # annotation row height (collapsed when labels off)
    t, u = fmt(pid, value, units)
    note = u or (sensor_label(pid, lang).upper() if show_label else "")
    s = ah - 2
    iw = s + 2 if (pid.get("icon") and show_label) else 0
    nf = fit(d, note, w - iw - 2 * pad, ah, round(ah * 0.9)) if note else font(7)
    nw = d.textlength(note, font=nf) if note else 0
    total = iw + nw
    ax = x0 + (w - total) / 2  # centred annotation: icon then unit/label, one row
    if pid.get("icon") and show_label:
        draw_icon(d, pid["icon"], ax, y0 + pad + 1, s, fg)
        ax += s + 2
    if note:
        d.text((ax, y0 + pad + ah / 2), note, font=nf, fill=fg, anchor="lm")
    _value(d, (x0 + pad + 1, y0 + pad + ah, x1 - pad - 1, y1 - 2), t, "", fg, start=h, mono=True)


def _tiles(d, W, H, snap, cfg, screen, regen, text, lang):
    pids = {p["name"]: p for p in cfg["pids"]}
    units, values = cfg.get("units", {}), snap["values"]
    bar = round(min(W, H) * (0.2 if regen else 0.15))
    s = round(bar * 0.66)
    d.rectangle((0, 0, W - 1, bar - 1), fill=BLACK)
    if regen:
        draw_icon(d, "flame", 4, round((bar - s) / 2), s, WHITE)
        msg = text["regen_bar"]
        d.text((s + 10, bar / 2), msg, font=fit(d, msg, W - s - 16, s, s), fill=WHITE, anchor="lm")
    else:
        right_slot = screen.get("top_right")
        right = _slot_pid(right_slot) if right_slot else ""
        rt = ""
        if right in pids:
            t, u = fmt(_eff(pids[right], right_slot), values.get(right), units)
            rt = t + u
        # narrow panels: shrink until status left + value right + icons all fit without touching
        while s > 7:
            need = s + 7 + d.textlength(snap["status"], font=font(s))
            if rt:
                need += 10 + s + 4 + d.textlength(rt, font=font(s)) + 4
            if need <= W - 6:
                break
            s -= 1
        iy = round((bar - s) / 2)
        draw_icon(d, "link", 3, iy, s, WHITE)
        d.text((s + 7, bar / 2), snap["status"], font=font(s), fill=WHITE, anchor="lm")
        if rt:
            tw = d.textlength(rt, font=font(s))
            d.text((W - 4, bar / 2), rt, font=font(s), fill=WHITE, anchor="rm")
            icon = "warn" if is_alert(_eff(pids[right], right_slot), values.get(right)) else _eff(pids[right], right_slot).get("icon", "")
            draw_icon(d, icon, W - 8 - tw - s, iy, s, WHITE)

    bottom_row = screen.get("bottom", [])
    show_label, show_bar = screen.get("labels", True), screen.get("bar", True)

    def cell_for(slot):
        name = _slot_pid(slot)
        return _eff(pids[name], slot), values.get(name)

    if H > W:  # portrait: every cell gets a full-width row; columns cannot fit the narrow panel
        rows = len(screen["main"]) + len(bottom_row)
        rh = (H - bar) / rows
        i = 0
        for slots, cell in ((screen["main"], _hero), (bottom_row, _compact)):
            for slot in slots:
                y0, y1 = round(bar + i * rh), round(bar + (i + 1) * rh)
                eff, v = cell_for(slot)
                cell(d, (0, y0, W, y1), eff, v, units, lang, show_label, show_bar)
                if i:
                    d.line((0, y0, W, y0), fill=BLACK, width=2)
                i += 1
    else:
        split = H - round(H * 0.3) if bottom_row else H
        for row, (top, bot), cell in ((screen["main"], (bar, split), _hero), (bottom_row, (split, H), _compact)):
            n = len(row)
            for i, slot in enumerate(row):
                x0, x1 = round(i * W / n), round((i + 1) * W / n)
                eff, v = cell_for(slot)
                cell(d, (x0, top, x1, bot), eff, v, units, lang, show_label, show_bar)
                if i:
                    d.line((x0, top, x0, bot), fill=BLACK, width=2)
        if bottom_row:
            d.line((0, split, W, split), fill=BLACK, width=2)


# ---------------------------------------------------------------- list screen


def _list(d, W, H, snap, cfg, screen, regen, text, lang):
    """One sensor per row: label left, value right, optional fill bar under the value.

    Works identically in portrait and landscape (rows stack vertically), so it is the
    densest glanceable layout on the tall 122x250 mounting.
    """
    pids = {p["name"]: p for p in cfg["pids"]}
    units, values = cfg.get("units", {}), snap["values"]
    bar = round(min(W, H) * (0.2 if regen else 0.15))
    s = round(bar * 0.66)
    d.rectangle((0, 0, W - 1, bar - 1), fill=BLACK)
    if regen:
        draw_icon(d, "flame", 4, round((bar - s) / 2), s, WHITE)
        msg = text["regen_bar"]
        d.text((s + 10, bar / 2), msg, font=fit(d, msg, W - s - 16, s, s), fill=WHITE, anchor="lm")
    else:
        d.text((4, bar / 2), snap["status"], font=font(s), fill=WHITE, anchor="lm")
        title = screen.get("title") or ""
        if title:
            d.text((W - 4, bar / 2), title.upper(), font=fit(d, title, W * 0.5, s, s, mono=True), fill=WHITE, anchor="rm")
    rows = screen.get("rows", [])
    rh = (H - bar) / max(1, len(rows))
    pad = max(4, round(min(W, H) * 0.04))
    show_label = screen.get("labels", True)
    for i, slot in enumerate(rows):
        eff = _eff(pids[_slot_pid(slot)], slot)
        v = values.get(eff["name"])
        y0, y1 = round(bar + i * rh), round(bar + (i + 1) * rh)
        alert = is_alert(eff, v)
        fg = WHITE if alert else BLACK
        if alert:
            d.rectangle((0, y0, W - 1, y1 - 1), fill=BLACK)
        has_bar = bool(eff.get("bar_max")) and screen.get("bar", True) and eff.get("bar", True)
        lab_h = round((y1 - y0) * (0.62 if has_bar else 1.0))
        t, u = fmt(eff, v, units)
        uf = font(max(8, round(lab_h * 0.4)))
        uw = d.textlength(u, font=uf) + 2 if u else 0
        vf = fit(d, t, W * 0.55, lab_h, round(lab_h * 0.95), mono=True)
        vw = d.textlength(t, font=vf)
        mid = y0 + lab_h / 2
        d.text((W - pad, mid), t, font=vf, fill=fg, anchor="rm")
        if u:
            d.text((W - pad - vw - 2, mid), u, font=uf, fill=fg, anchor="rm")
        if show_label:
            lx = pad * 2
            if eff.get("icon"):
                iw = round(lab_h * 0.55)
                draw_icon(d, eff["icon"], lx, round(mid - iw / 2), iw, fg)
                lx += iw + 4
            lab = sensor_label(eff, lang).upper()
            lf = fit(d, lab, W - pad - vw - uw - lx - 6, lab_h, round(lab_h * 0.42), mono=True)
            d.text((lx, mid), lab, font=lf, fill=fg, anchor="lm")
        if has_bar:
            bh = max(5, round((y1 - y0) * 0.16))
            _bar(d, (pad * 2, y1 - bh - 2, W - pad * 2, y1 - 2), _frac(eff, v), fg)
        if i:
            d.line((0, y0, W, y0), fill=BLACK, width=2)


# ---------------------------------------------------------------- offline card


def _offline(d, W, H, snap, cfg, text, lang):
    icon, title, sub = text[snap["status"]]
    pids = {p["name"]: p for p in cfg["pids"]}
    first = cfg["screens"][0]
    if first["type"] == "focus":
        names = [_slot_pid(first["pid"])]
    elif first["type"] == "list":
        names = [_slot_pid(s) for s in first.get("rows", [])[:2]]
    else:
        names = [_slot_pid(s) for s in first.get("main", [])[:2]]
    if temp := cfg.get("regen", {}).get("temp_pid"):
        names.append(temp)
    parts = []
    for name in dict.fromkeys(names):
        v = snap.get("last", {}).get(name)
        if name in pids and v is not None:
            t, u = fmt(pids[name], v, cfg.get("units", {}))
            parts.append(f"{sensor_label(pids[name], lang)} {t}{u}")

    # Last known DPF values occupy the bottom third; without them, centre across the whole panel.
    top_h = round(H * 0.66) if parts else H
    if W >= H:
        pad, gap = max(6, round(W * 0.04)), max(6, round(W * 0.035))
        s = min(round(top_h * 0.54), round(W * 0.21))
        max_tw = W - 2 * pad - s - gap
        tf = fit(d, title, max_tw, top_h * 0.32, round(min(H * 0.24, top_h * 0.36)))
        sf = fit(d, sub, max_tw, top_h * 0.16, round(min(H * 0.11, top_h * 0.18)))
        tl, tt, tr, tb = d.textbbox((0, 0), title, font=tf, anchor="lt")
        sl, st, sr, sb = d.textbbox((0, 0), sub, font=sf, anchor="lt")
        tw, th = tr - tl, tb - tt
        sw, sh = sr - sl, sb - st
        line_gap = max(4, round(top_h * 0.06))
        total_w = s + gap + max(tw, sw)
        x0 = max(pad, round((W - total_w) / 2))
        tx = x0 + s + gap
        iy = round((top_h - s) / 2)
        ty = round((top_h - (th + line_gap + sh)) / 2)
        draw_icon(d, icon, x0, iy, s, BLACK)
        d.text((tx - tl, ty - tt), title, font=tf, fill=BLACK, anchor="lt")
        d.text((tx - sl, ty + th + line_gap - st), sub, font=sf, fill=BLACK, anchor="lt")
    else:
        pad = max(6, round(W * 0.06))
        s = min(round(W * 0.42), round(top_h * 0.28))
        tf = fit(d, title, W - 2 * pad, top_h * 0.15, round(W * 0.2))
        sf = fit(d, sub, W - 2 * pad, top_h * 0.1, round(W * 0.11))
        _, tt, _, tb = d.textbbox((0, 0), title, font=tf, anchor="mt")
        _, st, _, sb = d.textbbox((0, 0), sub, font=sf, anchor="mt")
        th, sh = tb - tt, sb - st
        g1, g2 = max(8, round(top_h * 0.06)), max(4, round(top_h * 0.03))
        y0 = round((top_h - (s + g1 + th + g2 + sh)) / 2)
        draw_icon(d, icon, round((W - s) / 2), y0, s, BLACK)
        d.text((W / 2, y0 + s + g1 - tt), title, font=tf, fill=BLACK, anchor="mt")
        d.text((W / 2, y0 + s + g1 + th + g2 - st), sub, font=sf, fill=BLACK, anchor="mt")

    if parts:
        d.line((0, top_h, W, top_h), fill=BLACK, width=2)
        if W >= H:
            line = text["last"] + " " + "   ".join(parts)
            d.text((W / 2, (top_h + H) / 2), line, font=fit(d, line, W - 12, (H - top_h) * 0.48, round(H * 0.16)),
                   fill=BLACK, anchor="mm")
        else:
            lines = [text["last"], *parts]
            row_h = (H - top_h - 6) / len(lines)
            for i, line in enumerate(lines):
                f = fit(d, line, W - 12, row_h * 0.72, round(row_h * 0.72))
                d.text((W / 2, top_h + 3 + (i + 0.5) * row_h), line, font=f, fill=BLACK, anchor="mm")


def render(snap: dict, cfg: dict, size: tuple[int, int], screen: int = 0, regen: bool | None = None) -> Image.Image:
    W, H = size
    img = Image.new("1", size, WHITE)
    d = ImageDraw.Draw(img)
    lang = cfg["display"].get("language", "en")
    text = TEXT.get(lang, TEXT["en"])
    if snap["status"] in OFFLINE:
        _offline(d, W, H, snap, cfg, text, lang)
    else:
        sc = cfg["screens"][screen % len(cfg["screens"])]
        if regen is None:  # standalone rendering (tests, previews); the main loop passes its hysteresis state
            regen = regen_active(snap["values"], cfg.get("regen", {}))
        {"focus": _focus, "tiles": _tiles, "list": _list}[sc["type"]](d, W, H, snap, cfg, sc, regen, text, lang)
        if sc.get("invert"):
            img = ImageChops.invert(img)
    return ImageChops.invert(img) if cfg["display"].get("invert", False) else img
