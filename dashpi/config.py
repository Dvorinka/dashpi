"""Config load, validation and atomic save. The web app writes through validate(), so it is the trust boundary."""

import json
import logging
import os
import re
import tempfile
from pathlib import Path

from .icons import ICONS

# Read-only diagnostic services only: mode 01 (live data), 09 (vehicle info), 22 (UDS read DID).
# Anything that writes, resets or runs routines on the ECU (2E, 31, 11, 10, ...) is rejected.
READ_CMD = re.compile(r"0[19][0-9A-F]{2}|22[0-9A-F]{4}")
PID_AT = {"ATRV"}
PROBE_AT = {"ATRV", "ATI", "ATDP"}
log = logging.getLogger("dashpi.config")

HEADER = re.compile(r"[0-7][0-9A-F]{2}")  # 11-bit CAN ID
NAME = re.compile(r"[a-z0-9_]{1,24}")
MAC = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")
LANGUAGES = ("en", "cs")
MAX_SCREENS = 8


def _parse(path: Path) -> dict:
    return validate(json.loads(path.read_text(encoding="utf-8")))


def load_config(path: str) -> dict:
    """Load config with fallbacks; never raises for a broken file.

    The boot partition is FAT32 and the Pi loses power without warning: a truncated or corrupt
    dashpi.json must not crash-loop the service. Fall back to the .bak copy, then to the
    package defaults, logging loudly either way so the cause is visible in the diagnostics.
    """
    p = Path(path)
    for candidate, label in ((p, "config"), (p.with_name(p.name + ".bak"), "backup config")):
        try:
            return _parse(candidate)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("%s %s is broken (%s: %s); trying fallback", label, candidate, type(e).__name__, e)
    default = Path(__file__).with_name("default-config.json")
    log.error("config and backup both unreadable; booting package defaults from %s", default)
    return _parse(default)


def save_config(path: str, cfg: dict) -> None:
    """Atomic save with backup copy and directory fsync.

    Write-then-rename alone is not enough on FAT32: the directory entries need their own fsync,
    concurrent saves need unique temp names, and even then a power cut can lose the file, so a
    .bak copy is maintained for load_config's fallback.
    """
    p = Path(path)
    data = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        try:  # backup copy for the corruption fallback; best-effort since the primary is already safe
            bak = p.with_name(p.name + ".bak")
            bak.write_text(data, encoding="utf-8")
            with os.fdopen(os.open(bak, os.O_RDONLY)) as bf:
                os.fsync(bf.fileno())
        except OSError:
            pass
        dirfd = os.open(p.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def valid_cmd(cmd: str, at_allowed: set[str]) -> bool:
    return bool(READ_CMD.fullmatch(cmd)) or cmd in at_allowed


def expand(arg: str) -> list[str]:
    """'221100-1110' -> 221100..221110. The range end may drop the shared prefix."""
    if "-" not in arg:
        return [arg.upper()]
    a, b = arg.upper().split("-")
    b = a[: len(a) - len(b)] + b
    return [f"{i:0{len(a)}X}" for i in range(int(a, 16), int(b, 16) + 1)]


SCAN_MAX_IDS = 256


def scan_cmds(rng: str) -> list[str]:
    """Expand and validate a scan range. Read-only single-frame requests, capped so a scan always ends."""
    if not isinstance(rng, str) or len(rng) > 24 or not re.fullmatch(r"[0-9A-Fa-f]{4,6}(-[0-9A-Fa-f]{1,6})?", rng.strip()):
        raise ValueError("range must look like 221100-11FF")
    cmds = expand(rng.strip())
    if len(cmds) > SCAN_MAX_IDS:
        raise ValueError(f"at most {SCAN_MAX_IDS} IDs per scan")
    if not all(valid_cmd(c, set()) and len(c) in (4, 6) for c in cmds):
        raise ValueError("scans are read-only: 01xx or 22xxxx IDs")
    return cmds


def _num(d: dict, key: str, default, lo: float, hi: float, where: str):
    v = d.get(key, default)
    if v is None and default is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ValueError(f"{where}: {key} must be a number in {lo}..{hi}, got {v!r}")
    return v


def _str(d: dict, key: str, max_len: int, where: str) -> str:
    v = d.get(key, "")
    if not isinstance(v, str) or len(v) > max_len:
        raise ValueError(f"{where}: {key} must be text up to {max_len} chars")
    return v


def _slot(v, enabled: set, where: str) -> dict:
    """One screen slot: a sensor name, optionally with per-slot display overrides.

    Plain strings normalize to {"pid": name}. Overrides: label (short text), decimals,
    unit (display-only; the raw value is shown unconverted), bar (show fill bar), icon.
    """
    if isinstance(v, str):
        v = {"pid": v}
    if not isinstance(v, dict):
        raise ValueError(f"{where}: each slot must be a sensor name or an object with pid")
    name = v.get("pid")
    if not isinstance(name, str) or name not in enabled:
        raise ValueError(f"{where} shows {name!r}, which is unknown or switched off")
    out = {"pid": name}
    if "label" in v:
        out["label"] = _str(v, "label", 16, where)
    if "unit" in v:
        out["unit"] = _str(v, "unit", 8, where)
    if "icon" in v:
        if v["icon"] not in ("", *ICONS):
            raise ValueError(f"{where}: unknown icon {v['icon']!r}")
        out["icon"] = v["icon"]
    for key, lo, hi in (("decimals", 0, 3),):
        if key in v:
            out[key] = _num(v, key, v[key], lo, hi, where)
    if "bar" in v:
        if not isinstance(v["bar"], bool):
            raise ValueError(f"{where}: bar must be true or false")
        out["bar"] = v["bar"]
    return out


def _slots(d: dict, key: str, lo: int, hi: int, enabled: set, where: str) -> list:
    v = d.get(key, [])
    if not isinstance(v, list):
        raise ValueError(f"{where}: {key} needs {lo}..{hi} sensors")
    out = [_slot(x, enabled, where) for x in v if x not in ("", None)]
    if not lo <= len(out) <= hi:
        raise ValueError(f"{where}: {key} needs {lo}..{hi} sensors")
    return out


def _range(v, where: str) -> list:
    if not isinstance(v, list) or len(v) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in v) or v[0] >= v[1]:
        raise ValueError(f"{where}: range must be [min, max] numbers with min < max, got {v!r}")
    return v


def _candidates(cands, where: str) -> list:
    """Alternative DIDs probed at connect time; the poller binds the first plausible answer.

    Each candidate overrides the sensor's cmd/decode for testing. Whitelisted keys only,
    so a phone-edited config cannot smuggle arbitrary fields into the poller.
    """
    if not isinstance(cands, list) or not 1 <= len(cands) <= 8:
        raise ValueError(f"{where}: candidates must be a list of 1..8 objects")
    out = []
    for c in cands:
        if not isinstance(c, dict):
            raise ValueError(f"{where}: each candidate must be an object")
        c = {k: c[k] for k in ("cmd", "header", "session", "start", "length", "scale", "offset", "signed", "range") if k in c}
        ccmd = str(c.get("cmd", "")).upper().replace(" ", "")
        if not ccmd or not valid_cmd(ccmd, PID_AT):
            raise ValueError(f"{where}: candidate request must be a read (01xx, 09xx, 22xxxx) or ATRV, got {ccmd!r}")
        c["cmd"] = ccmd
        if "header" in c:
            c["header"] = str(c["header"]).upper()
            if not HEADER.fullmatch(c["header"]):
                raise ValueError(f"{where}: candidate header must be an 11-bit CAN ID like 7E0")
        if "session" in c and c["session"] not in ("ext", ""):
            raise ValueError(f"{where}: candidate session must be 'ext' or empty")
        for key, lo, hi in (("start", 0, 32), ("length", 1, 4), ("scale", -1e6, 1e6), ("offset", -1e6, 1e6)):
            if key in c:
                c[key] = _num(c, key, c[key], lo, hi, where)
        if "signed" in c and not isinstance(c["signed"], bool):
            raise ValueError(f"{where}: candidate signed must be true or false")
        if "range" in c:
            c["range"] = _range(c["range"], where)
        out.append(c)
    return out


def validate_pid(p: dict) -> dict:
    if not isinstance(p, dict):
        raise ValueError("each sensor must be an object")
    name = p.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"sensor name must be lowercase letters, digits or _ (got {name!r})")
    where = f"sensor {name}"
    p["cmd"] = cmd = str(p.get("cmd", "")).upper().replace(" ", "")
    if cmd and not valid_cmd(cmd, PID_AT):
        raise ValueError(f"{where}: request must be a read (01xx, 09xx, 22xxxx) or ATRV, got {cmd!r}")
    if "header" in p:
        p["header"] = str(p["header"]).upper()
        if not HEADER.fullmatch(p["header"]):
            raise ValueError(f"{where}: header must be an 11-bit CAN ID like 7E0")
    _num(p, "start", 0, 0, 32, where)
    _num(p, "length", 1, 1, 4, where)
    _num(p, "scale", 1, -1e6, 1e6, where)
    _num(p, "offset", 0, -1e6, 1e6, where)
    _num(p, "decimals", 0, 0, 3, where)
    _num(p, "interval_s", 3, 0.5, 600, where)
    for opt in ("stale_s", "warn_above", "warn_below", "bar_max"):
        _num(p, opt, None, -1e6, 1e6, where)
    if p.get("bar_max") is not None and p["bar_max"] <= 0:
        raise ValueError(f"{where}: bar_max must be above 0")
    for flag in ("signed", "enabled", "verify"):
        if not isinstance(p.get(flag, False), bool):
            raise ValueError(f"{where}: {flag} must be true or false")
    if "range" in p:
        p["range"] = _range(p["range"], where)
    if "candidates" in p:
        p["candidates"] = _candidates(p["candidates"], where)
    _str(p, "label", 10, where)
    _str(p, "title", 24, where)
    _str(p, "unit", 8, where)
    _str(p, "note", 400, where)
    _str(p, "group", 16, where)
    if p.get("icon", "") not in ("", *ICONS):
        raise ValueError(f"{where}: unknown icon {p['icon']!r}")
    p.pop("titles", None)  # library-only fields
    p.pop("labels", None)
    return p


def validate_screen(s: dict, i: int, enabled: set[str]) -> dict:
    where = f"screen {i + 1}"
    if not isinstance(s, dict) or s.get("type") not in ("focus", "tiles", "list"):
        raise ValueError(f"{where}: type must be focus, tiles or list")
    _str(s, "title", 24, where)
    for key in ("invert", "bar", "labels"):
        if key in s and not isinstance(s[key], bool):
            raise ValueError(f"{where}: {key} must be true or false")
    if s["type"] == "focus":
        s["pid"] = _slot(s.get("pid"), enabled, where)
        s["sub"] = _slots(s, "sub", 0, 3, enabled, where)
    elif s["type"] == "list":
        s["rows"] = _slots(s, "rows", 1, 6, enabled, where)
    else:
        s["main"] = _slots(s, "main", 1, 3, enabled, where)
        s["bottom"] = _slots(s, "bottom", 0, 4, enabled, where)
        if s.get("top_right"):
            s["top_right"] = _slot(s["top_right"], enabled, where)
    return s


def validate(cfg: dict) -> dict:
    pids = cfg.get("pids")
    if not isinstance(pids, list) or not 1 <= len(pids) <= 40:
        raise ValueError("pids must be a list of 1..40 sensors")
    names = set()
    for p in pids:
        validate_pid(p)
        if p["name"] in names:
            raise ValueError(f"duplicate sensor name {p['name']!r}")
        names.add(p["name"])
    enabled = {p["name"] for p in pids if p.get("enabled", True)}

    screens = cfg.get("screens")
    if not isinstance(screens, list) or not 1 <= len(screens) <= MAX_SCREENS:
        raise ValueError(f"screens must be a list of 1..{MAX_SCREENS}")
    for i, s in enumerate(screens):
        validate_screen(s, i, enabled)

    regen = cfg.setdefault("regen", {})
    _num(regen, "temp_c", 500, 100, 1000, "regen")
    _num(regen, "temp_off_c", None, 50, 1000, "regen")
    for key in ("pid", "temp_pid", "soot_pid"):
        if regen.get(key) and regen[key] not in enabled:
            regen[key] = ""  # a switched-off sensor simply stops feeding regen detection

    units = cfg.setdefault("units", {})
    if units.get("temperature", "C") not in ("C", "F") or units.get("speed", "km/h") not in ("km/h", "mph"):
        raise ValueError("units: temperature C|F, speed km/h|mph")

    disp = cfg.setdefault("display", {})
    if disp.get("rotate", 0) not in (0, 90, 180, 270):
        raise ValueError("display.rotate must be 0, 90, 180 or 270")
    if not isinstance(disp.setdefault("invert", False), bool):
        raise ValueError("display.invert must be true or false")
    if disp.setdefault("language", "en") not in LANGUAGES:
        raise ValueError("display.language must be en or cs")
    _num(disp, "refresh_s", 3, 1, 60, "display")
    _num(disp, "full_refresh_every", 50, 1, 1000, "display")
    _num(disp, "full_refresh_s", 600, 30, 86400, "display")
    _num(disp, "cycle_s", 0, 0, 3600, "display")
    _num(disp, "screen", 0, 0, len(screens) - 1, "display")
    _num(disp, "regen_screen", None, 0, len(screens) - 1, "display")

    led = cfg.setdefault("led", {})
    if led.setdefault("mode", "status") not in ("sd", "off", "on", "status"):
        raise ValueError("led.mode must be sd, off, on or status")

    bt = cfg.setdefault("bluetooth", {})
    bt["mac"] = str(bt.get("mac", "")).upper()
    if bt["mac"] and not MAC.fullmatch(bt["mac"]):
        raise ValueError("bluetooth.mac must look like AA:BB:CC:DD:EE:FF, or be empty for auto-search")
    if bt.setdefault("kind", "") not in ("", "classic", "ble"):
        raise ValueError("bluetooth.kind must be classic, ble or empty")
    _str(bt, "name", 64, "bluetooth")
    _num(bt, "channel", None, 1, 30, "bluetooth")
    _num(bt, "timeout_s", 3.0, 0.5, 30, "bluetooth")
    return cfg
