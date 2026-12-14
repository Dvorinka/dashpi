"""Offline stand-in for a connected Elm327: same connect/query/close, plus a fake adapter search.

Values are synthetic: a 300 s loop with soot building up, a 60 s regen at the end of each loop,
and an 8 s Bluetooth drop every 180 s to exercise reconnect and the offline screens. Payloads are
encoded from the sensor config, so the real decode path runs. The fake ECU reports a supported-PID
bitmap without oil temp (015C) and fuel rate (015E), like many VAG diesels.
"""

import math
import random
import time

from .bt import Candidate, LinkError

CYCLE, REGEN = 300.0, 60.0
SUPPORTED = {0x04, 0x05, 0x0B, 0x0C, 0x0D, 0x0F, 0x10, 0x1F, 0x2F, 0x31, 0x33, 0x42, 0x46, 0x49, 0x78, 0x7A, 0x7C}


def encode(pid: dict, value: float) -> bytes:
    """Inverse of poller.decode: physical value -> payload bytes per the sensor's scale/offset."""
    n, signed = pid.get("length", 1), pid.get("signed", False)
    raw = round((value - pid.get("offset", 0)) / pid.get("scale", 1))
    lo, hi = (-(1 << (8 * n - 1)), (1 << (8 * n - 1)) - 1) if signed else (0, (1 << (8 * n)) - 1)
    raw = max(lo, min(hi, raw))
    return bytes(pid.get("start", 0)) + raw.to_bytes(n, "big", signed=signed)


def bitmap(base: int, supported: set[int]) -> bytes:
    bits = 0
    for i in range(32):
        pid = base + i + 1
        if pid in supported or (i == 31 and any(p > pid for p in supported)):
            bits |= 1 << (31 - i)
    return bits.to_bytes(4, "big")


def value(name: str, t: float) -> float | None:
    phase = t % CYCLE
    regen = phase >= CYCLE - REGEN
    soot = 18.0 - 12.0 * (phase - (CYCLE - REGEN)) / REGEN if regen else 6.0 + 12.0 * phase / (CYCLE - REGEN)
    noise = random.uniform(-1, 1)
    rpm = 800 + 1200 * (0.5 + 0.5 * math.sin(t / 7)) + 20 * noise
    load = 20 + 30 * (0.5 + 0.5 * math.sin(t / 7))
    return {
        "rpm": rpm,
        "load": load,
        "speed": max(0.0, 60 + 30 * math.sin(t / 23)),
        "coolant": min(90.0, 20 + t * 0.5),
        "battery": 14.2 + 0.05 * noise,
        "ecu_volts": 14.1 + 0.05 * noise,
        "soot_calc": soot,
        "soot_meas": soot * 1.05,
        "soot_alt": soot * 0.97,
        "regen_time": (phase - (CYCLE - REGEN)) if regen else 0,
        "dpf_temp": (610 if regen else 250 + 60 * math.sin(t / 31)) + 5 * noise,
        "egt1": (560 if regen else 230 + 60 * math.sin(t / 31)) + 5 * noise,
        "dpf_dp": soot * 0.12,
        "regen_active": 1.0 if regen else 0.0,
        "map": 100 + load * 1.4,
        "baro": 98.0,
        "maf": 8 + load * 0.6,
        "intake_temp": 28 + 2 * noise,
        "ambient": 6.0,
        "pedal": max(0.0, load - 15),
        "runtime": t / 60,
        "fuel_level": 62.0,
        "dist_clear": 18234.0,
    }.get(name)  # unknown names behave like an unsupported request


class Simulator:
    version = "ELM327 v1.5 (simulated)"

    def __init__(self, pids: list[dict], start_at: float = 0.0, drop_every: float = 180, drop_for: float = 8):
        self.configure(pids)
        self.t0 = time.monotonic() - start_at
        self.drop_every, self.drop_for = drop_every, drop_for
        self.connected = False
        self.link = type("SimLink", (), {"kind": "ble"})()

    def configure(self, pids: list[dict]) -> None:
        # A DID is a property of the car: when several sensors share one request (a user duplicates
        # one, or a scan-save copies it), the entry whose value the sim can generate must win,
        # otherwise the pretend ECU would go silent just because a sensor was renamed.
        self.pids = {}
        for p in pids:
            cmd = p["cmd"].upper()
            cur_known = cmd in self.pids and value(self.pids[cmd]["name"], 0) is not None
            if cmd not in self.pids or (value(p["name"], 0) is not None and not cur_known):
                self.pids[cmd] = p

    def _t(self) -> float:
        return time.monotonic() - self.t0

    def _dropped(self) -> bool:
        return bool(self.drop_every) and self._t() % self.drop_every >= self.drop_every - self.drop_for

    def connect(self) -> None:
        if self._dropped():
            raise LinkError("sim: adapter out of range")
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def scan(self) -> list[Candidate]:
        return [Candidate("Vgate iCar Pro (sim)", "AA:BB:CC:00:11:22", "ble", -58, False, True),
                Candidate("OBDII", "11:22:33:44:55:66", "classic", -71, True, True)]

    def query(self, header: str, cmd: str, session: str | None = None) -> bytes | str | None:
        if not self.connected or self._dropped():
            self.connected = False
            raise LinkError("sim: link dropped")
        cmd = cmd.upper()
        if cmd.startswith("01") and len(cmd) == 4 and int(cmd[2:], 16) % 0x20 == 0:
            return bitmap(int(cmd[2:], 16), SUPPORTED)
        if cmd.startswith("01") and len(cmd) == 4 and int(cmd[2:], 16) not in SUPPORTED:
            return None
        if cmd in ("ATI", "ATDP"):
            return {"ATI": "ELM327 v1.5", "ATDP": "ISO 15765-4 (CAN 11/500)"}[cmd] + "\r\r>"
        pid = self.pids.get(cmd)
        v = value(pid["name"], self._t()) if pid else None
        if v is None:
            return "NO DATA\r\r>" if cmd.startswith("AT") else None
        if cmd.startswith("AT"):
            return f"{v:.1f}V\r\r>"
        return encode(pid, v)
