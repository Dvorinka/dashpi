"""Main loop: find and keep the adapter, poll, pick the screen, draw, serve the phone."""

import copy
import json
import logging
import os
import signal
import socket
import threading
import time

from . import bt, logs
from .config import save_config
from .elm327 import EcuOffline, Elm327, LinkError
from .led import Led, state_for
from .poller import Poller
from .regenstats import RegenStats
from .render import debounce_regen, regen_active, render

log = logging.getLogger("dashpi")

STALL_S = 60.0  # link up, ECU on, yet nothing decoded for this long: re-initialise the adapter
AUTO_TRY = 4  # adapters to try per search, best ranked first


def sd_notify(msg: str) -> None:
    """systemd Type=notify / WatchdogSec support without a dependency. No-op outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError as e:
        log.debug("sd_notify: %s", e)


def _slot_name(slot) -> str:
    return slot["pid"] if isinstance(slot, dict) else slot


def screen_names(screen: dict) -> set[str]:
    if screen["type"] == "focus":
        return {_slot_name(screen["pid"]), *(_slot_name(s) for s in screen.get("sub", []))}
    if screen["type"] == "list":
        return {_slot_name(s) for s in screen.get("rows", [])}
    names = {_slot_name(s) for s in screen.get("main", [])} | {_slot_name(s) for s in screen.get("bottom", [])}
    if screen.get("top_right"):
        names.add(_slot_name(screen["top_right"]))
    return names


class App:
    def __init__(self, cfg: dict, config_path: str, sim: bool, sim_at: float, display, web: bool):
        logs.ensure_ring()
        self.cfg, self.config_path, self.sim, self.display = cfg, config_path, sim, display
        b = cfg["bluetooth"]
        self.target: tuple[str, str, str] = (b.get("mac", ""), b.get("kind", ""), b.get("name", ""))  # address, kind, name of the adapter in use
        if sim:
            from .sim import Simulator

            self.source = Simulator(cfg["pids"], start_at=sim_at)
        else:
            self.source = Elm327(self._open_link, cfg["bluetooth"].get("timeout_s", 3.0), cfg["elm"].get("protocol", "6"))
        self.poller = Poller(self.source, cfg["pids"], cfg["elm"].get("default_header", "7E0"))
        init_idx = cfg["display"].get("screen", 0) % len(cfg["screens"])
        self.poller.focus = screen_names(cfg["screens"][init_idx]) | {
            n for n in (cfg.get("regen", {}).get("pid"), cfg.get("regen", {}).get("temp_pid")) if n
        }
        self.led = Led()
        self.led.set_mode(cfg.get("led", {}).get("mode", "status"))
        stats_path = os.path.join(os.path.dirname(os.path.abspath(config_path)), "dashpi-stats.json")
        self.stats = RegenStats(stats_path)
        self.link_up = self.searching = False
        self.last_error: str = ""
        self.adapter_scan: dict | None = None
        self.scan: dict | None = None  # active DID scan: header, cmds, idx, hits, error
        self.regen = False  # hysteresis memory for temperature-inferred regen detection
        self._regen_raw: bool | None = None  # last raw regen signal + when it last changed (debounce)
        self._regen_raw_at = 0.0
        self.backoff, self.next_connect, self.next_render = 2.0, 0.0, 0.0
        self.last_frame, self.last_screen, self.last_beat = None, None, 0.0
        self._boot_mono = time.monotonic()
        self._boot_diag_done = False
        self._last_diag_save = 0.0
        self._diag_busy = False
        self.shared = self.server = None
        if web and cfg.get("web", {}).get("enabled", True):
            from . import web as webapp

            self.shared = webapp.Shared(cfg, config_path, sim)
            w = cfg.get("web", {})
            self.server = webapp.start(self.shared, w.get("host", "0.0.0.0"), w.get("port", 8080))

    # ------------------------------------------------------------ adapter

    def _open_link(self):
        address, kind, _ = self.target
        return bt.open_link(address, kind, self.cfg["bluetooth"].get("channel"))

    def _remember(self, address: str, kind: str, name: str) -> None:
        """Persist the adapter that worked, so the next boot connects straight to it."""
        b = self.cfg["bluetooth"]
        ch = getattr(self.source.link, "channel", None) if kind == "classic" else None
        name = name or b.get("name", "")
        if (b.get("mac"), b.get("kind"), b.get("name"), b.get("channel")) == (address, kind, name, ch):
            return
        new = copy.deepcopy(self.cfg)
        new["bluetooth"].update(mac=address, kind=kind, name=name)
        if ch is not None:
            new["bluetooth"]["channel"] = ch
        else:
            new["bluetooth"].pop("channel", None)
        try:
            save_config(self.config_path, new)
        except OSError as e:
            log.warning("could not remember adapter: %s", e)
        self.cfg = new
        if self.shared:
            self.shared.set_config(new)
        log.info("remembered adapter %s (%s, %s, ch=%s)", name or "?", address, kind, ch)

    def _beat(self, now: float | None = None, force: bool = False) -> None:
        t = time.monotonic() if now is None else now
        if force or t - self.last_beat > 10:
            sd_notify("WATCHDOG=1")
            self.last_beat = t

    def _maybe_save_diag(self, reason: str, force: bool = False) -> None:
        diag_path = logs.get_diag_file()
        if self.sim or not diag_path or self._diag_busy:
            return
        now = time.monotonic()
        if not force and now - self._last_diag_save < 30.0:
            return
        self._diag_busy = True
        self._last_diag_save = now
        cfg = copy.deepcopy(self.cfg)
        if self.shared:
            with self.shared.cond:
                state_dict = json.loads(self.shared.state_json)
        else:
            state_dict = {
                "adapter": {"address": self.target[0], "kind": self.target[1], "name": self.target[2],
                            "version": getattr(self.source, "version", ""), "connected": self.link_up,
                            "last_error": self.last_error},
                "adapter_scan": self.adapter_scan,
            }

        def _worker() -> None:
            try:
                text = logs.collect_diagnostics(cfg, state_dict)
                if logs.write_diagnostics(diag_path, text):
                    log.info("saved diagnostics to %s (%s)", diag_path, reason)
            except Exception:  # noqa: BLE001 - best-effort diagnostics
                log.debug("background diagnostics save failed", exc_info=True)
            finally:
                self._diag_busy = False

        threading.Thread(target=_worker, name="diag-save", daemon=True).start()

    def _connect(self) -> None:
        if self.sim:
            self.source.connect()
            self.target = ("AA:BB:CC:00:11:22", "ble", "Vgate iCar Pro (sim)")
            self.last_error = ""
            return
        b = self.cfg["bluetooth"]
        if b.get("mac"):
            self._beat(force=True)
            log.info("connecting to configured adapter mac=%s kind=%r name=%r", b["mac"], b.get("kind", ""), b.get("name", ""))
            self.target = (b["mac"], b.get("kind", ""), b.get("name", ""))
            self.source.connect()
            self.last_error = ""
            self._remember(b["mac"], self.source.link.kind, b.get("name", ""))
            return
        self.searching = True
        self._draw(time.monotonic(), force=True)
        self._beat(force=True)
        try:
            cands = bt.scan(seconds=5.0)
        finally:
            self.searching = False
        if not cands:
            raise LinkError("no OBD adapter in range")
        errors = []
        for c in cands[:AUTO_TRY]:
            self._beat(force=True)
            log.info("trying scanned candidate %s (%s, %r, rssi=%s)", c.address, c.kind, c.name, c.rssi)
            self.target = (c.address, c.kind, c.name)
            try:
                self.source.connect()
            except LinkError as e:
                errors.append(f"{c.name or c.address}: {e}")
                continue
            self.last_error = ""
            self._remember(c.address, self.source.link.kind, c.name)
            return
        raise LinkError("adapters found but none answered as an ELM327: " + "; ".join(errors))

    def _drop(self, why: str, now: float) -> None:
        log.warning("link lost: %s", why)
        self.last_error = why
        self.source.close()
        self.link_up, self.next_connect = False, now + 1.0
        if self.scan and not self.scan.get("finished"):
            self.scan["error"] = "link lost"
            self.scan["stop"] = True

    # ------------------------------------------------------------ config from the phone

    def _apply(self, new: dict) -> None:
        bt_changed = new["bluetooth"] != self.cfg["bluetooth"]
        invert_changed = new["display"].get("invert", False) != self.cfg["display"].get("invert", False)
        rotate_changed = new["display"].get("rotate", 0) != self.cfg["display"].get("rotate", 0)
        self.cfg = new
        self.poller.reconfigure(new["pids"])
        if self.sim:
            self.source.configure(new["pids"])
        self.display.rotate = new["display"].get("rotate", 0)
        self.led.set_mode(new.get("led", {}).get("mode", "status"))
        if invert_changed or rotate_changed:
            self.last_frame = None
            self.last_screen = None  # force a full e-paper refresh when flipping polarity or rotation
        self.next_render = 0.0
        if bt_changed:
            b = new["bluetooth"]
            self.target = (b.get("mac", ""), b.get("kind", ""), b.get("name", ""))
            if not self.sim:
                self._drop("adapter changed from the phone", time.monotonic())
                self.last_error = ""
                self.next_connect, self.backoff = 0.0, 2.0

    def _run_jobs(self) -> None:
        """Probe and adapter-search requests from the web thread, executed here so the adapter has one owner."""
        for job in self.shared.take_jobs():
            try:
                if job["kind"] == "pidscan":
                    if self.scan and not self.scan.get("finished"):
                        job["result"] = {"error": "a scan is already running"}
                    elif not self.link_up:
                        job["result"] = {"error": "no link to the adapter"}
                    else:
                        self.scan = {"header": job["header"], "cmds": job["cmds"], "idx": 0, "hits": [], "error": None}
                        job["result"] = {"started": True, "total": len(job["cmds"])}
                elif job["kind"] == "pidscan_cancel":
                    if self.scan and not self.scan.get("finished"):
                        self.scan["error"] = "cancelled"
                        self.scan["stop"] = True
                    job["result"] = {"cancelled": True}
                elif job["kind"] == "scan":
                    self._beat(force=True)
                    self.adapter_scan = {"active": True, "adapters": [], "error": None, "ts": time.time()}
                    self._draw(time.monotonic())
                    try:
                        cands = self.source.scan() if self.sim else bt.scan(seconds=5.0, include_all=True)
                        adapters = [c.as_dict() for c in cands]
                        self.adapter_scan = {"active": False, "adapters": adapters, "error": None, "ts": time.time()}
                        job["result"] = {"adapters": adapters}
                    except Exception as e:
                        self.adapter_scan = {"active": False, "adapters": [], "error": str(e), "ts": time.time()}
                        raise
                    finally:
                        self._beat(force=True)
                        self._draw(time.monotonic())
                        self.next_render = 0.0
                        self._maybe_save_diag("adapter scan")
                elif not self.link_up:
                    job["result"] = {"error": "no link to the adapter"}
                else:
                    resp = self.source.query(job["header"], job["cmd"])
                    if resp is None:
                        job["result"] = {"hex": None, "error": "no data (not supported, or negative response)"}
                    elif isinstance(resp, str):
                        job["result"] = {"text": resp.replace("\r", " ").replace(">", "").strip()}
                    else:
                        job["result"] = {"hex": resp.hex(" ").upper()}
            except EcuOffline as e:
                job["result"] = {"error": f"ECU offline: {e}"}
            except LinkError as e:
                job["result"] = {"error": str(e)}
                if job["kind"] != "scan":
                    self._drop(str(e), time.monotonic())
            except Exception as e:  # a phone request must never take the display down
                log.exception("web job failed")
                job["result"] = {"error": f"internal error: {e}"}
            finally:
                job["done"].set()

    # ------------------------------------------------------------ DID scan

    SCAN_BURST = 3  # IDs per loop iteration, after the due sensors: scanning never starves polling
    SCAN_TIMEOUT = 1.0  # a DID that does not exist usually gets a fast negative; this is the worst case

    def _scan_burst(self) -> None:
        s = self.scan
        if not s or s.get("finished") or not self.link_up:
            return
        for _ in range(self.SCAN_BURST):
            if s["idx"] >= len(s["cmds"]) or s.get("stop"):
                break
            cmd = s["cmds"][s["idx"]]
            try:
                resp = self.source.query(s["header"], cmd, self.SCAN_TIMEOUT) if not self.sim                     else self.source.query(s["header"], cmd)
            except EcuOffline:
                s["error"] = "ECU offline (ignition on?)"
                s["stop"] = True
                return
            if resp is not None:
                hit = {"cmd": cmd}
                if isinstance(resp, str):
                    hit["text"] = resp.replace("\r", " ").replace(">", "").strip()
                else:
                    hit["hex"] = resp.hex(" ").upper()
                s["hits"].append(hit)
            s["idx"] += 1
        if s["idx"] >= len(s["cmds"]) or s.get("stop"):
            s["finished"] = True
            log.info("scan %s done: %d of %d answered%s", s["header"], len(s["hits"]), len(s["cmds"]),
                     f" ({s['error']})" if s["error"] else "")
            self.next_render = 0.0  # publish the result now, not at the next draw tick

    def scan_status(self) -> dict | None:
        if not self.scan:
            return None
        s = self.scan
        # stop is set for every terminal abort (cancel, link lost, ECU offline); the burst loop marks
        # natural completion. A link drop never re-enters the burst, so stop alone must end the scan here.
        finished = bool(s.get("finished") or s.get("stop"))
        return {"active": not finished, "done": s["idx"], "total": len(s["cmds"]), "hits": s["hits"],
                "error": s["error"] if finished else None, "header": s["header"]}

    # ------------------------------------------------------------ drawing

    def _screen(self, now: float, regen: bool) -> int:
        d = self.cfg["display"]
        n = len(self.cfg["screens"])
        if regen and d.get("regen_screen") is not None:
            return d["regen_screen"] % n
        if d.get("cycle_s"):
            return int(now // d["cycle_s"]) % n
        return d.get("screen", 0) % n

    def _draw(self, now: float, force: bool = False) -> None:
        snap = self.poller.snapshot(now, self.link_up, self.sim, self.searching)
        prev_regen = self.regen
        raw_regen = regen_active(snap["values"], self.cfg.get("regen", {}), prev=prev_regen)
        if raw_regen != self._regen_raw:
            self._regen_raw, self._regen_raw_at = raw_regen, now
        regen = debounce_regen(raw_regen, prev_regen, now, self._regen_raw_at)
        self.regen = regen  # hysteresis memory; offline frames evaluate False and reset it, which matches reality
        if snap["status"] in ("LIVE", "SIM"):  # never infer edges from stale or missing data
            rule = self.cfg.get("regen", {})
            if regen != prev_regen:
                log.info("DPF regen %s (temp=%s soot=%s)", "STARTED" if regen else "FINISHED",
                         snap["values"].get(rule.get("temp_pid") or ""), snap["values"].get(rule.get("soot_pid") or ""))
            self.stats.update(now, time.time(), regen, snap["values"].get("speed"),
                              snap["values"].get(rule.get("soot_pid") or ""))
            for n, v in self.stats.sensor_values().items():
                if n in self.poller.next_due:  # only sensors still present in the config
                    self.poller.values[n] = (v, now)
            snap = self.poller.snapshot(now, self.link_up, self.sim, self.searching)
        idx = self._screen(now, regen)
        self.led.state = state_for(snap["status"], regen)
        self.poller.focus = screen_names(self.cfg["screens"][idx]) | {
            n for n in (self.cfg["regen"].get("pid"), self.cfg["regen"].get("temp_pid")) if n}
        frame = render(snap, self.cfg, self.display.size, idx, regen)
        raw = frame.tobytes()
        if force or raw != self.last_frame:  # e-paper: never redraw an identical frame
            self.display.show(frame, full=idx != self.last_screen)
            self.last_frame, self.last_screen = raw, idx
        if self.shared:
            adapter = {"address": self.target[0], "kind": self.target[1], "name": self.target[2],
                       "version": getattr(self.source, "version", ""), "connected": self.link_up,
                       "last_error": self.last_error}
            self.shared.publish(snap, frame, self.cfg, idx, regen, adapter, self.scan_status(), self.adapter_scan, raw=raw)

    # ------------------------------------------------------------ loop

    def step(self) -> None:
        now = time.monotonic()
        if self.shared:
            if new := self.shared.take_pending():
                self._apply(new)
            self.poller.all_fast = self.shared.viewers > 0
        if not self.link_up and now >= self.next_connect:
            try:
                self._connect()
                self.link_up, self.backoff = True, 2.0
                self.poller.reset_link()
            except LinkError as e:
                self.last_error = str(e)
                self.next_render = 0.0
                log.warning("connect failed (%s), retry in %.0fs", e, self.backoff)
                self.next_connect, self.backoff = time.monotonic() + self.backoff, min(self.backoff * 2, 30.0)
                self._maybe_save_diag("connect failed")
        try:
            if self.shared:
                self._run_jobs()
            if self.link_up:
                self.poller.tick(now)
                self._scan_burst()
                last = self.poller.last_data
                if self.poller.ecu_ok and last and now - last > STALL_S:
                    self._drop(f"no data for {STALL_S:.0f}s, re-initialising adapter", now)
        except LinkError as e:
            self._drop(str(e), now)
        if now >= self.next_render:
            self._draw(now)
            self.next_render = now + self.cfg["display"].get("refresh_s", 2.0)
            if self.scan and not self.scan.get("finished"):
                self.next_render = min(self.next_render, now + 1.0)
        self.led.tick(now)
        self._beat(now)
        if not self._boot_diag_done and now - self._boot_mono >= 45.0:
            self._boot_diag_done = True
            self._maybe_save_diag("post-boot", force=True)
        elif self._boot_diag_done and now - self._last_diag_save >= 900.0:
            # Long drives: keep a fresh snapshot on the card so a power cut mid-drive
            # still leaves recent state + the DEBUG ring (raw ELM replies) behind.
            self._maybe_save_diag("periodic")

    def run(self, once: bool = False) -> int:
        stop = False

        def _stop(*_):
            nonlocal stop
            stop = True
            if self.shared:
                self.shared.wake.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        sd_notify("READY=1")
        try:
            while not stop:
                self.step()
                if once and self.last_frame is not None:
                    break
                dt = 0.08 if (self.led.mode == "status" and self.led.state in ("slow", "fast")) else 0.4
                if self.shared:
                    self.shared.wake.wait(dt)
                    self.shared.wake.clear()
                else:
                    time.sleep(dt)
        finally:
            sd_notify("STOPPING=1")
            self.led.close()
            self.display.close()
            self.source.close()
        return 0
