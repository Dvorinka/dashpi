"""Diagnostic logging: in-memory ring buffer, power-cut-safe file persistence, and full system report."""

import concurrent.futures
import json
import logging
import logging.handlers
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

FMT = "%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s: %(message)s"
DATEFMT = "%H:%M:%S"
_LOG_TARGETS = (("dashpi", logging.DEBUG), ("bleak", logging.INFO), ("waveshare_epd", logging.INFO))


class RingHandler(logging.Handler):
    """Thread-safe bounded ring of formatted log lines."""

    def __init__(self, maxlen: int = 600):
        super().__init__(logging.DEBUG)
        self._buf: deque[str] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self.setFormatter(logging.Formatter(FMT, DATEFMT))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # noqa: BLE001 - logging must never raise
            return
        with self._lock:
            self._buf.append(line)

    def tail(self, n: int = 300) -> list[str]:
        with self._lock:
            if n <= 0:
                return []
            items = list(self._buf)
            return items[-n:]

    def text(self, n: int = 300) -> str:
        return "\n".join(self.tail(n))


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that survives OSError and fsyncs periodically for power-cut safety."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._last_sync = 0.0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
            if self.stream:
                now = time.monotonic()
                if record.levelno >= logging.WARNING or now - self._last_sync >= 1.5:
                    self.stream.flush()
                    os.fsync(self.stream.fileno())
                    self._last_sync = now
        except OSError:
            pass

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - logging override
        if isinstance(sys.exc_info()[1], OSError):
            return
        super().handleError(record)


RING = RingHandler(600)
_log_file: str | None = None
_file_handler: SafeRotatingFileHandler | None = None
_console_handler: logging.Handler | None = None


def ensure_ring() -> RingHandler:
    """Idempotently attach RING to dashpi, bleak, and waveshare_epd loggers."""
    for name, min_level in _LOG_TARGETS:
        lg = logging.getLogger(name)
        if lg.level == logging.NOTSET or lg.level > min_level:
            lg.setLevel(min_level)
        if RING not in lg.handlers:
            lg.addHandler(RING)

    logging.getLogger("PIL").setLevel(logging.WARNING)
    return RING


def setup(log_file: str | None = None) -> RingHandler:
    """Configure console logging, RING buffer, and optional rotating log file."""
    global _log_file, _file_handler, _console_handler
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)

    if not root.handlers:
        h = logging.StreamHandler()
        h.setLevel(logging.INFO)
        h.setFormatter(logging.Formatter(FMT, DATEFMT))
        root.addHandler(h)
        _console_handler = h
    else:
        for h in root.handlers:
            if h is _console_handler or isinstance(h, logging.StreamHandler):
                h.setFormatter(logging.Formatter(FMT, DATEFMT))

    ensure_ring()

    if _file_handler is not None:
        for name, _ in _LOG_TARGETS:
            lg = logging.getLogger(name)
            if _file_handler in lg.handlers:
                lg.removeHandler(_file_handler)
        try:
            _file_handler.close()
        except OSError:
            pass
        _file_handler = None

    _log_file = log_file
    if log_file:
        fh = SafeRotatingFileHandler(log_file, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8", delay=True)
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter(FMT, DATEFMT))
        for name, _ in _LOG_TARGETS:
            logging.getLogger(name).addHandler(fh)
        _file_handler = fh

    return RING


def get_lines(n: int = 300) -> list[str]:
    return RING.tail(n)


def get_text(n: int = 300) -> str:
    return RING.text(n)


def get_log_file() -> str | None:
    return _log_file


def get_diag_file() -> str | None:
    if not _log_file:
        return None
    return os.path.join(os.path.dirname(_log_file), "dashpi-diag.txt")


def _run_cmd(argv: list[str], timeout: float = 2.0, max_chars: int = 12000) -> str:
    if not shutil.which(argv[0]):
        return "(not installed)"
    try:
        r = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"(timed out after {timeout:.1f}s)"
    except OSError as e:
        return f"(error: {e})"
    out = "\n".join(p for p in (r.stdout.strip(), r.stderr.strip()) if p).strip()
    if not out:
        return "(empty)" if r.returncode == 0 else f"(exit {r.returncode}, no output)"
    if len(out) > max_chars:
        out = "...[truncated]...\n" + out[-max_chars:]
    return out


def collect_diagnostics(cfg: dict | None = None, state: dict | None = None) -> str:
    """Build a self-contained diagnostics report for phone download, SSH, or SD-card inspection."""
    from . import bt

    now = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        uptime = Path("/proc/uptime").read_text(encoding="utf-8").split()[0] + "s"
    except OSError:
        uptime = "?"
    sections: list[str] = []

    def add(title: str, body: str) -> None:
        sections.append(f"=== {title} ===\n{body.strip()}")

    bt_cmds = [
        ("rfkill", ["rfkill", "list"]),
        ("hciconfig", ["hciconfig", "-a"]),
        ("bt_show", ["bluetoothctl", "show"]),
        ("bt_devices", ["bluetoothctl", "devices"]),
        ("bt_paired", ["bluetoothctl", "devices", "Paired"]),
    ]
    net_cmds = [
        ("boot_time", ["systemd-analyze", "time"]),
        ("dashpi_net", ["systemctl", "status", "--no-pager", "dashpi-net"]),
        ("ip", ["ip", "-br", "addr"]),
        ("nmcli_status", ["nmcli", "general", "status"]),
        ("nmcli_active", ["nmcli", "connection", "show", "--active"]),
        ("iw_info", ["iw", "dev", "wlan0", "info"]),
        ("iw_station", ["iw", "dev", "wlan0", "station", "dump"]),
    ]
    j_sys = ["journalctl", "-b", "--no-pager", "-n", "150", "-u", "dashpi", "-u", "dashpi-net", "-u", "bluetooth", "-u", "NetworkManager"]
    j_kern = ["journalctl", "-b", "-k", "--no-pager", "-n", "80", "-g", "brcm|bluetooth|hci|rfkill|wlan|dwc2|g_ether|usb|spi"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        bt_futs = [(cmd, pool.submit(_run_cmd, cmd)) for _, cmd in bt_cmds]
        net_futs = [(cmd, pool.submit(_run_cmd, cmd)) for _, cmd in net_cmds]
        j_sys_fut = pool.submit(_run_cmd, j_sys, 3.0)
        j_kern_fut = pool.submit(_run_cmd, j_kern, 3.0)
        bt_text = "\n\n".join(f"$ {' '.join(cmd)}\n{fut.result()}" for cmd, fut in bt_futs)
        net_text = "\n\n".join(f"$ {' '.join(cmd)}\n{fut.result()}" for cmd, fut in net_futs)
        j_sys_text = j_sys_fut.result()
        j_kern_text = j_kern_fut.result()

    summary = [
        f"timestamp: {now}",
        f"uptime:    {uptime}",
        f"hostname:  {socket.gethostname()}",
        f"platform:  {platform.platform()}",
        f"python:    {sys.version.split()[0]}",
        f"bt_env:    {bt.env_summary()}",
        f"log_file:  {_log_file}",
        f"diag_file: {get_diag_file()}",
    ]
    add("SUMMARY", "\n".join(summary))

    cfg_summary: dict = {}
    if cfg:
        cfg_summary = {
            "bluetooth": cfg.get("bluetooth"),
            "elm": cfg.get("elm"),
            "display": cfg.get("display"),
            "led": cfg.get("led"),
            "web": cfg.get("web"),
            "enabled_pids": sum(1 for p in cfg.get("pids", []) if p.get("enabled", True)),
        }
    state_summary: dict = {}
    if state:
        for k in ("status", "regen", "screen", "supported", "sim", "adapter", "adapter_scan", "scan"):
            if k in state:
                state_summary[k] = state[k]
    add("CONFIG & STATE", json.dumps({"config": cfg_summary, "state": state_summary}, indent=2, ensure_ascii=False))

    add("BLUETOOTH", bt_text)
    add("NETWORK", net_text)
    add("SYSTEMD JOURNALS", j_sys_text)
    add("KERNEL (BT/WIFI/USB/SPI)", j_kern_text)

    add("DASHPI MEMORY RING (DEBUG+)", get_text(600) or "(empty)")

    tail_text = "(no log file)"
    if _log_file:
        try:
            lines = Path(_log_file).read_text(encoding="utf-8", errors="replace").splitlines()
            tail_text = "\n".join(lines[-200:]) or "(empty file)"
        except OSError as e:
            tail_text = f"(unreadable: {e})"
    add("PERSISTENT LOG FILE TAIL", tail_text)

    return "\n\n".join(sections) + "\n"


def write_diagnostics(path: str, text: str) -> bool:
    """Atomically write diagnostics text to disk, ignoring OSError."""
    try:
        p = Path(path)
        tmp = p.with_name(p.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return True
    except OSError:
        return False
