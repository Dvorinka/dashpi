"""Phone control: stdlib HTTP server in background threads, one static page, a JSON API, live push (SSE).

The ELM327 belongs to the main loop. The web threads never touch it: config changes, probes and
adapter searches are handed over through Shared and executed between polls.

Security: anyone on the Pi's Wi-Fi can use this, so the network (WPA2 hotspot) is the boundary.
Within it, every request to the car is checked against the read-only whitelist in config.py, and
writes require Content-Type: application/json, which a foreign web page cannot send without a CORS
preflight this server never answers.
"""

import copy
import io
import json
import logging
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import logs
from .config import HEADER, MAC, PROBE_AT, save_config, scan_cmds, valid_cmd, validate
from .icons import ICONS, icon_png
from .library import ENGINE_PROFILES, LIBRARY, SENSOR_I18N, sensor_label
from .render import fmt, is_alert

log = logging.getLogger(__name__)
INDEX = Path(__file__).with_name("static") / "index.html"
MAX_BODY = 64 * 1024
EDITABLE = ("units", "regen", "screens", "pids", "led")
EDITABLE_DISPLAY = ("rotate", "invert", "refresh_s", "language", "screen", "cycle_s", "regen_screen")


class Shared:
    def __init__(self, cfg: dict, config_path: str, sim: bool):
        self.cond = threading.Condition()
        self.wake = threading.Event()
        self.cfg, self.config_path, self.sim = cfg, config_path, sim
        self.pending: dict | None = None
        self.state_json = json.dumps({"status": "WAIT", "items": [], "v": 0})
        self.frame, self.version, self.viewers = b"", 0, 0
        self._frame_img = None
        self._frame_raw: bytes | None = None
        self._frame_png: bytes | None = None
        self.jobs: queue.Queue = queue.Queue()

    # --- web thread side ---
    def config(self) -> dict:
        with self.cond:
            return copy.deepcopy(self.cfg)

    def _commit(self, new: dict) -> dict:
        validate(new)
        save_config(self.config_path, new)
        with self.cond:
            self.cfg = self.pending = new
        self.wake.set()
        return new

    def update_config(self, body: dict) -> dict:
        """Merge the editable sections into the running config, validate, persist, hand to the main loop."""
        new = self.config()
        for key in EDITABLE:
            if key in body:
                new[key] = body[key]
        for key in EDITABLE_DISPLAY:
            if key in body.get("display", {}):
                new["display"][key] = body["display"][key]
        return self._commit(new)

    def set_adapter(self, address: str, kind: str, name: str) -> dict:
        new = self.config()
        new["bluetooth"].update(mac=address, kind=kind, name=name)
        return self._commit(new)

    def apply_profile(self, profile_id: str) -> dict:
        """Stamp an engine family's DPF candidate sets onto the matching sensors and persist."""
        prof = ENGINE_PROFILES.get(profile_id)
        if not prof:
            raise ValueError(f"unknown engine profile {profile_id!r}")
        new = self.config()
        for p in new["pids"]:
            cands = prof["sensors"].get(p["name"])
            if cands is None:
                continue
            if cands:
                p["candidates"] = copy.deepcopy(cands)
            else:
                p.pop("candidates", None)  # empty set: family has no such DID, sensor reports unsupported
        new["engine_profile"] = profile_id
        log.info("engine profile applied: %s", profile_id)
        return self._commit(new)

    def submit(self, job: dict, timeout: float) -> dict:
        job.update(done=threading.Event(), result=None)
        self.jobs.put(job)
        self.wake.set()
        if not job["done"].wait(timeout):
            return {"error": "timed out waiting for the adapter"}
        return job["result"]

    def frame_png(self) -> bytes:
        with self.cond:
            if self._frame_png is not None:
                return self._frame_png
            img, ver = self._frame_img, self.version
        if img is None:
            return b""
        buf = io.BytesIO()
        img.convert("L").resize((img.width * 2, img.height * 2)).save(buf, "PNG")
        png = buf.getvalue()
        with self.cond:
            if self.version == ver:
                self._frame_png = self.frame = png
        return png

    # --- main loop side ---
    def set_config(self, cfg: dict) -> None:
        with self.cond:
            self.cfg = cfg

    def take_pending(self) -> dict | None:
        with self.cond:
            cfg, self.pending = self.pending, None
        return cfg

    def take_jobs(self) -> list[dict]:
        out = []
        while True:
            try:
                out.append(self.jobs.get_nowait())
            except queue.Empty:
                return out

    def publish(self, snap: dict, frame, cfg: dict, screen: int, regen: bool, adapter: dict,
                scan: dict | None = None, adapter_scan: dict | None = None, raw: bytes | None = None) -> None:
        units = cfg.get("units", {})
        lang = cfg.get("display", {}).get("language", "en")
        errors = snap.get("errors", {})
        items = []
        for p in cfg["pids"]:
            if not p.get("enabled", True):
                continue
            v = snap["values"].get(p["name"])
            health = snap["health"].get(p["name"], "waiting")
            old = v is None and health == "stale"  # phone keeps the last reading, dimmed
            text, unit = fmt(p, snap["last"].get(p["name"]) if old else v, units)
            item = {"name": p["name"], "label": sensor_label(p, lang), "icon": p.get("icon", ""),
                    "text": text, "unit": unit, "alert": is_alert(p, v), "verify": p.get("verify", False),
                    "health": health, "old": old, "cmd": snap.get("bound", {}).get(p["name"], p.get("cmd", ""))}
            if health == "nodata" and (err := errors.get(p["name"])):
                item["error"] = err
            items.append(item)
        if raw is None:
            raw = frame.tobytes()
        state = {"status": snap["status"], "regen": regen, "screen": screen, "items": items,
                 "adapter": adapter, "supported": snap["supported"], "sim": self.sim, "scan": scan,
                 "adapter_scan": adapter_scan}
        with self.cond:
            if raw != self._frame_raw:
                self._frame_raw = raw
                self._frame_img = frame
                self._frame_png = None
                self.frame = b""
                self.version += 1
            state["v"] = self.version
            new = json.dumps(state, ensure_ascii=False)
            if new != self.state_json:
                self.state_json = new
                self.cond.notify_all()


def make_handler(shared: Shared):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep journald quiet
            log.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str, cache: bool = False, disposition: str | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json")

        def _events(self) -> None:
            """Server-sent events: push state whenever it changes, ping every 15 s to keep the socket alive."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            with shared.cond:
                shared.viewers += 1
            last = None
            try:
                while True:
                    with shared.cond:
                        if shared.state_json == last:
                            shared.cond.wait(15)
                        state = shared.state_json
                    self.wfile.write(b": ping\n\n" if state == last else f"data: {state}\n\n".encode())
                    self.wfile.flush()
                    last = state
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with shared.cond:
                    shared.viewers -= 1

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":
                self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/events":
                self._events()
            elif path == "/api/state":
                with shared.cond:
                    body = shared.state_json.encode()
                self._send(200, body, "application/json")
            elif path == "/api/config":
                self._json(200, {"config": shared.config(), "icons": list(ICONS)})
            elif path == "/api/library":
                profiles = [{"id": pid, "labels": p["labels"]} for pid, p in ENGINE_PROFILES.items()]
                self._json(200, {"library": LIBRARY, "sensor_i18n": SENSOR_I18N, "profiles": profiles,
                                 "engine_profile": shared.config().get("engine_profile", "vag-ea288")})
            elif path == "/api/logs":
                qs = parse_qs(urlsplit(self.path).query)
                try:
                    n = int(qs.get("lines", ["300"])[0])
                except ValueError:
                    n = 300
                n = min(max(n, 1), 1000)
                if qs.get("download") == ["1"] or qs.get("format") == ["text"]:
                    lines = logs.get_lines(n)
                    body = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""
                    disp = 'attachment; filename="dashpi.log"' if qs.get("download") == ["1"] else None
                    self._send(200, body, "text/plain; charset=utf-8", disposition=disp)
                else:
                    self._json(200, {"lines": logs.get_lines(n), "log_file": logs.get_log_file()})
            elif path == "/api/diagnostics":
                qs = parse_qs(urlsplit(self.path).query)
                with shared.cond:
                    state = json.loads(shared.state_json)
                text = logs.collect_diagnostics(shared.config(), state)
                if diag_file := logs.get_diag_file():
                    logs.write_diagnostics(diag_file, text)
                disp = 'attachment; filename="dashpi-diagnostics.txt"' if qs.get("download") == ["1"] else None
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8", disposition=disp)
            elif path == "/frame.png":
                frame = shared.frame_png()
                if frame:
                    self._send(200, frame, "image/png")
                else:
                    self._json(503, {"error": "no frame yet"})
            elif path.startswith("/icon/") and path.endswith(".png") and path[6:-4] in ICONS:
                self._send(200, icon_png(path[6:-4]), "image/png", cache=True)
            else:
                self._json(404, {"error": "not found"})

        def _body(self) -> dict | None:
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._json(415, {"error": "send application/json"})
                return None
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BODY:
                self._json(413, {"error": "body too large or empty"})
                return None
            try:
                body = json.loads(self.rfile.read(n))
            except ValueError:
                self._json(400, {"error": "invalid JSON"})
                return None
            if not isinstance(body, dict):
                self._json(400, {"error": "expected a JSON object"})
                return None
            return body

        def _commit(self, fn) -> None:
            try:
                cfg = fn()
            except (ValueError, TypeError, KeyError, AttributeError) as e:
                log.warning("config rejected: %s", e)
                return self._json(400, {"error": str(e)})
            except OSError as e:
                log.warning("could not save config: %s", e)
                return self._json(500, {"error": f"could not save config: {e}"})
            self._json(200, {"config": cfg})

        def do_PUT(self):
            if urlsplit(self.path).path != "/api/config":
                return self._json(404, {"error": "not found"})
            if (body := self._body()) is not None:
                self._commit(lambda: shared.update_config(body))

        def do_POST(self):
            path = urlsplit(self.path).path
            body = self._body()
            if body is None:
                return
            if path == "/api/pidscan":
                if body.get("cancel"):
                    self._json(200, shared.submit({"kind": "pidscan_cancel"}, 10))
                    return
                header = str(body.get("header", "7E0")).upper()
                if not HEADER.fullmatch(header):
                    return self._json(400, {"error": "header must be an 11-bit CAN ID like 7E0"})
                try:
                    cmds = scan_cmds(str(body.get("range", "")))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                self._json(200, shared.submit({"kind": "pidscan", "header": header, "cmds": cmds}, 10))
            elif path == "/api/probe":
                header = str(body.get("header", "7E0")).upper()
                cmd = str(body.get("cmd", "")).upper().replace(" ", "")
                if not HEADER.fullmatch(header) or not valid_cmd(cmd, PROBE_AT):
                    return self._json(400, {"error": "read-only requests only: 01xx, 09xx, 22xxxx, ATRV, ATI, ATDP"})
                self._json(200, {"header": header, "cmd": cmd, **shared.submit({"kind": "probe", "header": header, "cmd": cmd}, 15)})
            elif path == "/api/profile":
                profile_id = str(body.get("id", ""))
                try:
                    self._commit(lambda: shared.apply_profile(profile_id))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
            elif path == "/api/adapter/scan":
                log.info("web: adapter scan requested")
                self._json(200, shared.submit({"kind": "scan"}, 60))
            elif path == "/api/adapter":
                address = str(body.get("address", "")).upper()
                kind = body.get("kind", "")
                name = str(body.get("name", ""))[:64]
                if address and not MAC.fullmatch(address):
                    return self._json(400, {"error": "address must look like AA:BB:CC:DD:EE:FF"})
                if kind not in ("", "classic", "ble"):
                    return self._json(400, {"error": "kind must be classic or ble"})
                log.info("web: adapter set address=%r kind=%r name=%r", address, kind, name)
                self._commit(lambda: shared.set_adapter(address, kind if address else "", name if address else ""))
            else:
                self._json(404, {"error": "not found"})

    return Handler


def start(shared: Shared, host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(shared))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    log.info("web app on http://%s:%d", host, server.server_address[1])
    return server
