"""dashpi: ELM327 -> e-paper DPF display with a phone web app.

  python -m dashpi run   [--config config.json] [--sim] [--sim-at 250] [--display png|epd] [--once] [--no-web]
  python -m dashpi scan                                  list OBD adapters in range (Classic and BLE)
  python -m dashpi probe [--header 7E0] 22114F 221100-11FF ...
"""

import argparse
import logging
import os
import sys

from . import bt, logs
from .config import PROBE_AT, expand, load_config, valid_cmd
from .elm327 import EcuOffline, Elm327

log = logging.getLogger("dashpi")


def make_display(cfg: dict, backend: str):
    d = cfg["display"]
    if backend == "epd":
        from .display import EpdDisplay

        return EpdDisplay(d["epd_module"], d.get("full_refresh_every", 60), d.get("full_refresh_s", 600), d.get("rotate", 0))
    from .display import PngDisplay

    return PngDisplay(d.get("png_path", "preview.png"), (d.get("width", 250), d.get("height", 122)),
                      rotate=d.get("rotate", 0))


def scan() -> int:
    cands = bt.scan()
    if not cands:
        print("no OBD adapters found. Ignition on? Adapter awake?", file=sys.stderr)
        return 1
    for c in cands:
        flags = " ".join(f for f, on in (("paired", c.paired), ("obd-name", c.named_obd)) if on)
        print(f"{c.address}  {c.kind:7}  {c.rssi if c.rssi is not None else '?':>4} dBm  {c.name}  {flags}")
    return 0


def probe(cfg: dict, header: str, args: list[str]) -> int:
    """Send raw read requests and print every positive answer. Use it to find your ECU's VAG data IDs."""
    cmds = [c for a in args for c in expand(a)]
    bad = [c for c in cmds if not valid_cmd(c, PROBE_AT)]
    if bad:
        print(f"refusing non-read requests: {' '.join(bad[:5])}", file=sys.stderr)
        return 2
    b = cfg["bluetooth"]
    if not b.get("mac"):
        print("no adapter remembered yet: run `dashpi run` once, or set bluetooth.mac", file=sys.stderr)
        return 2
    elm = Elm327(lambda: bt.open_link(b["mac"], b.get("kind", ""), b.get("channel")), b.get("timeout_s", 3.0),
                 cfg["elm"].get("protocol", "6"))
    elm.connect()
    hits = misses = 0
    try:
        for cmd in cmds:
            try:
                resp = elm.query(header, cmd)
            except EcuOffline as e:
                print(f"ECU offline ({e}). Turn the ignition on.", file=sys.stderr)
                return 1
            if resp:
                hits += 1
                print(f"{header} {cmd}  ->  {resp.strip() if isinstance(resp, str) else resp.hex(' ').upper()}")
            else:
                misses += 1
    finally:
        elm.close()
    print(f"{hits} answered, {misses} no data / negative", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="dashpi")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="find the adapter, poll the car, drive the display, serve the phone app")
    r.add_argument("--config", default="config.json")
    r.add_argument("--sim", action="store_true", help="synthetic data, no car or Bluetooth needed")
    r.add_argument("--sim-at", type=float, default=0.0, help="start the sim N seconds in (250 = regen)")
    r.add_argument("--display", choices=("epd", "png"), help="override display.backend")
    r.add_argument("--once", action="store_true", help="render a single frame and exit")
    r.add_argument("--no-web", action="store_true", help="do not start the phone web app")
    sub.add_parser("scan", help="list OBD adapters in range")
    p = sub.add_parser("probe", help="send raw read requests and print answers")
    p.add_argument("--config", default="config.json")
    p.add_argument("--header", default="7E0", help="CAN request ID; 7E0 = engine ECU")
    p.add_argument("requests", nargs="+", help="e.g. 22114F 221100-11FF 0100")
    a = ap.parse_args()

    log_file = (
        os.path.join(os.path.dirname(os.path.abspath(a.config)), "dashpi.log")
        if a.cmd == "run" and not a.once and not a.sim
        else None
    )
    logs.setup(log_file=log_file)
    if a.cmd == "scan":
        return scan()
    cfg = load_config(a.config)
    b = cfg["bluetooth"]
    log.info(
        "=== dashpi boot pid=%d cmd=%s config=%s log_file=%s bt=(mac=%r kind=%r ch=%r timeout=%.1fs) %s ===",
        os.getpid(),
        os.getpid(),
        a.cmd,
        a.config,
        log_file,
        b.get("mac", ""),
        b.get("kind", ""),
        b.get("channel"),
        b.get("timeout_s", 3.0),
        bt.env_summary(),
    )
    if a.cmd == "probe":
        return probe(cfg, a.header.upper(), a.requests)
    from .app import App

    display = make_display(cfg, a.display or cfg["display"].get("backend", "epd"))
    return App(cfg, a.config, a.sim, a.sim_at, display, web=not (a.no_web or a.once)).run(once=a.once)


if __name__ == "__main__":
    sys.exit(main())
