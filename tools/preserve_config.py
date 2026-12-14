#!/usr/bin/env python3
"""Carry user settings across a reflash: merge a salvaged dashpi.json onto the new seed.

Usage: preserve_config.py SALVAGED.json SEED.json OUT.json

User choices win for display/led/screens/bluetooth/regen/units/web/engine_profile and
per-sensor user fields (enabled, labels, custom decode of user-added sensors).
DPF candidate sensors (soot_calc, soot_meas, dpf_temp, km_since_regen) get their
cmd/candidates/range/decode refreshed from the seed so new engine probing survives
the flash. Sensors the user added that are not in the seed are kept whole.
"""

import copy
import json
import sys

REFRESH = {"soot_calc", "soot_meas", "dpf_temp", "km_since_regen"}
REFRESH_KEYS = ("cmd", "header", "candidates", "range", "start", "length", "scale", "offset", "signed")
USER_SECTIONS = ("display", "led", "screens", "regen", "units", "web", "engine_profile")


def merge(old: dict, seed: dict) -> dict:
    out = copy.deepcopy(seed)
    for key in USER_SECTIONS:
        if key in old:
            out[key] = copy.deepcopy(old[key])
    bt = dict(out.get("bluetooth", {}))
    bt.update({k: v for k, v in old.get("bluetooth", {}).items() if v not in ("", None)})
    out["bluetooth"] = bt
    seed_by_name = {p["name"]: p for p in out["pids"]}
    merged = []
    for p in old.get("pids", []):
        seed_p = seed_by_name.get(p["name"])
        if seed_p is None:
            merged.append(copy.deepcopy(p))  # user-added sensor: keep whole
            continue
        m = {**copy.deepcopy(seed_p), **copy.deepcopy(p)}
        if p["name"] in REFRESH:
            for k in REFRESH_KEYS:
                if k in seed_p:
                    m[k] = copy.deepcopy(seed_p[k])
                else:
                    m.pop(k, None)
        merged.append(m)
    names = {p["name"] for p in merged}
    merged += [p for p in out["pids"] if p["name"] not in names]
    out["pids"] = merged
    return out


def main() -> int:
    if len(sys.argv) != 4:
        print(__doc__, file=sys.stderr)
        return 2
    old = json.load(open(sys.argv[1]))
    seed = json.load(open(sys.argv[2]))
    out = merge(old, seed)
    with open(sys.argv[3], "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
