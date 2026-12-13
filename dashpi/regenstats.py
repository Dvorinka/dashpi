"""Regeneration statistics: watches the regen state and integrates speed into distance.

Exposes computed values as virtual sensors (empty cmd in config) by writing them into
Poller.values, so screens, the phone app and warnings treat them like any other sensor.

Persistence: small JSON next to the config file, written write-then-rename. Writes happen
when a regen ends and at most every SAVE_EVERY_S otherwise, so the SD card barely notices.
A regen interrupted by power loss is lost - ignition cuts power and the ECU stops the regen
anyway, so the partial burn never completes and there is nothing honest to report.
"""

import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger(__name__)

SAVE_EVERY_S = 900.0  # km_since changes while driving; flush occasionally, not every loop
SPEED_PID = "speed"  # integrated into km since regen when present and fresh

EMPTY = {"count": 0, "total_dur_s": 0.0, "last_end": None, "last_dur_s": None, "km_since": 0.0,
         "start_sum_g": 0.0, "start_n": 0}


class RegenStats:
    def __init__(self, path: str):
        self.path = Path(path)
        self.data = dict(EMPTY)
        self.active_since: float | None = None  # monotonic start of the regen in progress
        self._last_update: float | None = None
        self._last_save = 0.0
        self._dirty = False
        self.load()

    def load(self) -> None:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            for key in EMPTY:
                if isinstance(d.get(key), (int, float)) or key in ("last_end", "last_dur_s"):
                    self.data[key] = d.get(key, EMPTY[key])
        except (OSError, ValueError):
            pass  # first boot or a corrupt file: start clean

    def save(self) -> None:
        try:
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self._dirty = False
        except OSError as e:
            log.warning("stats not saved: %s", e)

    def update(self, mono: float, wall: float, regen: bool, speed_kmh: float | None, soot_g: float | None = None) -> None:
        """Feed fresh regen state. Call only when values are fresh (LIVE/SIM), never on stale data."""
        dt = 0.0 if self._last_update is None else max(0.0, min(mono - self._last_update, 30.0))
        self._last_update = mono
        if speed_kmh is not None and dt:
            dist = speed_kmh * dt / 3600.0
            if dist > 0:
                self.data["km_since"] += dist
                self._dirty = True
        if regen and self.active_since is None:
            self.active_since = mono
            if soot_g is not None and 0 < soot_g < 100:  # the load the ECU started burning at
                self.data["start_sum_g"] += soot_g
                self.data["start_n"] += 1
                self._dirty = True
        elif not regen and self.active_since is not None:
            dur = mono - self.active_since
            self.active_since = None
            if dur >= 30:  # shorter runs are temperature noise or a passing warm-up, not a regen
                self.data["count"] += 1
                self.data["total_dur_s"] += dur
                self.data["last_end"] = wall
                self.data["last_dur_s"] = dur
                self.data["km_since"] = 0.0
                log.info("regen finished after %.1f min (#%d)", dur / 60, self.data["count"])
                self._dirty = True
                self.save()
                self._last_save = mono
                return
        if self._dirty and mono - self._last_save > SAVE_EVERY_S:
            self.save()
            self._last_save = mono

    def sensor_values(self) -> dict[str, float]:
        d = self.data
        out = {"stat_km_since": round(d["km_since"], 1)}
        if d["count"]:
            out["stat_count"] = float(d["count"])
            out["stat_avg_min"] = round(d["total_dur_s"] / d["count"] / 60, 1)
        if d["last_end"]:
            out["stat_h_since"] = round((time.time() - d["last_end"]) / 3600, 1)
            out["stat_last_min"] = round(d["last_dur_s"] / 60, 1)
        if d.get("start_n"):
            out["stat_start_g"] = round(d["start_sum_g"] / d["start_n"], 1)
        return out
