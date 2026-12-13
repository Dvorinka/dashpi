"""Schedules sensor queries, decodes them, caches last-good values, tracks per-sensor health."""

import logging

from .elm327 import EcuOffline, parse_supported, parse_volts

log = logging.getLogger(__name__)

MISSES_BEFORE_NODATA = 3
NODATA_RETRY_S = 120.0
UNSUPPORTED_RETRY_S = 600.0
BACKGROUND_MIN_S = 15.0  # sensors not on the current screen, nobody watching the phone


def decode(pid: dict, resp: bytes | str | None) -> float | None:
    """value = int(payload[start:start+length]) * scale + offset. AT replies are parsed as volts."""
    if resp is None:
        return None
    if isinstance(resp, str):
        return parse_volts(resp)
    s, n = pid.get("start", 0), pid.get("length", 1)
    if len(resp) < s + n:
        return None
    raw = int.from_bytes(resp[s : s + n], "big", signed=pid.get("signed", False))
    return raw * pid.get("scale", 1) + pid.get("offset", 0)


def mode01_pid(cmd: str) -> int | None:
    return int(cmd[2:4], 16) if len(cmd) == 4 and cmd.startswith("01") else None


class Poller:
    def __init__(self, source, pids: list[dict], default_header: str):
        self.source = source
        self.default_header = default_header
        self.values: dict[str, tuple[float, float]] = {}  # name -> (value, monotonic time)
        self.focus: set[str] = set()  # names on the active screen: polled at full rate
        self.all_fast = False  # True while someone watches the live phone view
        self.reconfigure(pids)
        self.reset_link()

    def reconfigure(self, pids: list[dict]) -> None:
        """Apply a new sensor list (web edit). Cached values survive for names that still exist."""
        self.pids = [p for p in pids if p.get("enabled", True)]
        names = {p["name"] for p in self.pids}
        self.values = {k: v for k, v in self.values.items() if k in names}
        self.misses = {n: 0 for n in names}
        self.next_due = {n: 0.0 for n in names}
        self.errors: dict[str, str] = {}

    def reset_link(self) -> None:
        self.ecu_ok: bool | None = None  # None until the first OBD answer after (re)connect
        self.supported: set[int] | None = None  # mode 01 PIDs the ECU says it has
        self.last_data = None  # monotonic time of the last decoded value
        self.errors = {}
        for name in self.next_due:
            self.next_due[name] = 0.0
            self.misses[name] = 0

    def _detect_supported(self) -> None:
        """Walk the 0100/0120/... bitmaps once per connection so unsupported PIDs are never polled."""
        found: set[int] = set()
        base = 0
        while base <= 0xC0:
            payload = self.source.query(self.default_header, f"01{base:02X}")
            if not payload or isinstance(payload, str) or len(payload) < 4:
                break
            found |= parse_supported(base, payload)
            if base + 0x20 not in found:
                break
            base += 0x20
        self.supported = found
        log.info("ECU reports %d standard PIDs", len(found))

    def status_of(self, p: dict, now: float) -> str:
        pid = mode01_pid(p["cmd"])
        if pid is not None and self.supported and pid not in self.supported:
            return "unsupported"
        if self.misses.get(p["name"], 0) >= MISSES_BEFORE_NODATA:
            return "nodata"
        if p["name"] not in self.values:
            return "waiting"
        return "ok" if self.fresh(p["name"], now) is not None else "stale"

    def tick(self, now: float) -> None:
        """Query every due sensor once. LinkError propagates so the caller can reconnect."""
        ecu_down = False
        if self.supported is None:
            try:
                self._detect_supported()
                if self.supported:
                    self.ecu_ok = True
            except EcuOffline as e:
                if self.ecu_ok is not False:
                    log.info("ECU offline: %s", e)
                self.ecu_ok = False
                ecu_down = True
        ordered = [p for p in self.pids if p["name"] in self.focus] + [
            p for p in self.pids if p["name"] not in self.focus
        ]
        for p in ordered:
            name = p["name"]
            if not p["cmd"] or now < self.next_due[name]:  # no cmd: virtual sensor, fed not polled
                continue
            interval = p.get("interval_s", 3.0)
            if name not in self.focus and not self.all_fast:
                interval = max(interval * 5, BACKGROUND_MIN_S)
            self.next_due[name] = now + interval
            if self.status_of(p, now) == "unsupported":
                self.next_due[name] = now + UNSUPPORTED_RETRY_S
                continue
            is_at = p["cmd"].upper().startswith("AT")
            if ecu_down and not is_at:
                continue
            try:
                v = decode(p, self.source.query(p.get("header", self.default_header), p["cmd"]))
            except EcuOffline as e:
                if self.ecu_ok is not False:
                    log.info("ECU offline: %s", e)
                self.ecu_ok = False
                ecu_down = True
                continue
            if v is None:
                self.misses[name] += 1
                why = getattr(self.source, "last_raw", "") or "no reply"
                self.errors[name] = why
                if self.misses[name] == MISSES_BEFORE_NODATA:
                    log.warning("%s (%s) not answering (%s), retrying every %.0fs", name, p["cmd"], why, NODATA_RETRY_S)
                if self.misses[name] >= MISSES_BEFORE_NODATA:
                    self.next_due[name] = now + NODATA_RETRY_S
                continue
            self.misses[name] = 0
            self.errors.pop(name, None)
            self.values[name] = (v, now)
            self.last_data = now
            if not is_at:
                if self.ecu_ok is not True:
                    self.supported = None  # ECU (re)appeared: re-read its PID list next tick
                self.ecu_ok = True

    def fresh(self, name: str, now: float) -> float | None:
        """Last value if it is younger than the sensor's stale_s, else None (rendered as --)."""
        hit = self.values.get(name)
        if hit is None:
            return None
        pid = next((p for p in self.pids if p["name"] == name), {})
        interval = pid.get("interval_s", 3.0)
        if name not in self.focus and not self.all_fast:
            interval = max(interval * 5, BACKGROUND_MIN_S)
        stale_s = pid.get("stale_s", max(10.0, 3 * interval))
        return hit[0] if now - hit[1] <= stale_s else None

    def snapshot(self, now: float, link_up: bool, sim: bool, searching: bool = False) -> dict:
        if searching:
            status = "SEARCHING"
        elif not link_up:
            status = "NO LINK"
        elif self.ecu_ok is None:
            status = "WAIT"
        elif not self.ecu_ok:
            status = "ECU OFF"
        else:
            status = "SIM" if sim else "LIVE"
        return {
            "status": status,
            "values": {p["name"]: self.fresh(p["name"], now) for p in self.pids},
            "last": {name: v for name, (v, _) in self.values.items()},  # for the offline card
            "health": {p["name"]: self.status_of(p, now) for p in self.pids},
            "errors": dict(self.errors),
            "supported": sorted(self.supported) if self.supported else [],
        }
