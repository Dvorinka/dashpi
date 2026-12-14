"""Sensors you can add with one tap from the phone. Standard SAE J1979 mode 01 unless marked verify.

`verify: True` = community-reported VAG data ID or uncertain scaling. Check against VCDS/OBDeleven
before trusting it. Labels and titles carry English/Czech defaults per display language.
"""

# Candidate DID sets per DPF quantity, keyed by engine family. Order = probe priority;
# the poller binds the first that answers plausibly. Sources: Golf 7 GTD Torque PID
# research (SAULGoodman1337/Golf7_GTD_Torque_Custom_PIDS), T6 CXEB reports, VCDS MVB lore.
# 114E/114F/1156 only answer inside an extended diagnostic session (10 03) on EA288.
_C_2609 = {"cmd": "222609", "signed": True, "length": 2, "scale": 0.01, "range": [0, 80]}
_C_208B = {"cmd": "22208B", "length": 2, "scale": 0.01, "range": [0, 80]}
_C_114F = {"cmd": "22114F", "session": "ext", "length": 2, "scale": 0.01, "range": [0, 80]}
_C_1ABE = {"cmd": "221ABE", "signed": True, "length": 2, "scale": 0.01, "range": [-10, 80]}
_C_208C = {"cmd": "22208C", "length": 2, "scale": 0.01, "range": [-10, 80]}
_C_114E = {"cmd": "22114E", "session": "ext", "length": 2, "scale": 0.01, "range": [-10, 80]}
_C_017C = {"cmd": "017C", "start": 1, "length": 2, "scale": 0.1, "offset": -40, "range": [-40, 900]}
_C_11B2 = {"cmd": "2211B2", "length": 2, "scale": 0.1, "offset": -273.1, "range": [-40, 900]}
_C_11B2X = {"cmd": "2211B2", "session": "ext", "length": 2, "scale": 0.1, "offset": -273.1, "range": [-40, 900]}
_C_0178 = {"cmd": "0178", "start": 1, "length": 2, "scale": 0.1, "offset": -40, "range": [-40, 900]}
_C_0179 = {"cmd": "0179", "start": 1, "length": 2, "scale": 0.1, "offset": -40, "range": [-40, 900]}
_C_1ABA = {"cmd": "221ABA", "length": 2, "scale": 0.1, "range": [0, 100000]}
_C_208D = {"cmd": "22208D", "length": 2, "scale": 0.1, "range": [0, 100000]}
_C_1156 = {"cmd": "221156", "session": "ext", "length": 2, "scale": 0.001, "range": [0, 100000]}

ENGINE_PROFILES = {
    "vag-ea288": {
        "labels": {"en": "VW/Audi/Skoda EA288 diesel (Golf 7, Octavia, Superb…)",
                   "cs": "VW/Audi/Škoda EA288 diesel (Golf 7, Octavia, Superb…)"},
        "sensors": {
            "soot_calc": [_C_2609, _C_208B, _C_114F],
            "soot_meas": [_C_1ABE, _C_208C, _C_114E],
            "dpf_temp": [_C_017C, _C_11B2, _C_11B2X, _C_0178],
            "km_since_regen": [_C_1ABA, _C_208D, _C_1156],
        },
    },
    "vag-ea189": {
        "labels": {"en": "VW/Audi/Skoda EA189 diesel (older 2.0/1.6 TDI)",
                   "cs": "VW/Audi/Škoda EA189 diesel (starší 2.0/1.6 TDI)"},
        "sensors": {
            "soot_calc": [_C_114F, _C_2609],
            "soot_meas": [_C_114E, _C_1ABE],
            "dpf_temp": [_C_11B2, _C_11B2X, _C_017C, _C_0178],
            "km_since_regen": [_C_1156, _C_1ABA],
        },
    },
    "vag-ea288evo": {
        "labels": {"en": "VW/Audi/Skoda EA288 evo diesel (2020+)",
                   "cs": "VW/Audi/Škoda EA288 evo diesel (2020+)"},
        "sensors": {
            "soot_calc": [_C_2609, _C_114F],
            "soot_meas": [_C_1ABE, _C_114E],
            "dpf_temp": [_C_11B2, _C_11B2X, _C_017C, _C_0178],
            "km_since_regen": [_C_1ABA, _C_1156],
        },
    },
    "generic": {
        "labels": {"en": "Generic diesel (standard OBD-II only)",
                   "cs": "Obecný diesel (pouze standardní OBD-II)"},
        "sensors": {
            "soot_calc": [],
            "soot_meas": [],
            "dpf_temp": [_C_017C, _C_0178, _C_0179],
            "km_since_regen": [],
        },
    },
}

LIBRARY = [
    # DPF
    {"group": "DPF", "name": "soot_calc", "label": "Soot", "icon": "dpf", "cmd": "22114F", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20, "warn_above": 18,
     "range": [0, 80],
     "candidates": ENGINE_PROFILES["vag-ea288"]["sensors"]["soot_calc"],
     "verify": True, "labels": {"en": "Soot", "cs": "Saze"}, "titles": {"en": "DPF SOOT LOAD", "cs": "ZAPLNĚNÍ DPF"},
     "note": "Candidates are probed at connect; the first plausible answer wins. 22114F needs an extended session (10 03) on EA288 and answers 7F2231 in the default session - our CUSB did exactly that. 2609/208B are the default-session EA288 candidates reported by Golf 7 GTD/CXEB owners. Verify against VCDS before trusting the scale."},
    {"group": "DPF", "name": "soot_meas", "label": "Soot m", "icon": "dpf", "cmd": "22208C", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20,
     "range": [-10, 80],
     "candidates": ENGINE_PROFILES["vag-ea288"]["sensors"]["soot_meas"],
     "verify": True, "labels": {"en": "Soot m", "cs": "Saze m"}, "titles": {"en": "SOOT MEASURED", "cs": "SAZE MĚŘENÉ"}},
    {"group": "DPF", "name": "soot_alt", "label": "Soot b", "icon": "dpf", "cmd": "22208B", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20,
     "verify": True, "labels": {"en": "Soot b", "cs": "Saze b"}, "titles": {"en": "SOOT (ALT)", "cs": "SAZE (ALT.)"}},
    {"group": "DPF", "name": "regen_time", "label": "Regen", "icon": "flame", "cmd": "22207D", "header": "7E0",
     "length": 2, "unit": "s", "interval_s": 5,
     "verify": True, "labels": {"en": "Regen", "cs": "Regen"}, "titles": {"en": "REGEN DURATION", "cs": "DÉLKA REGENERACE"}},
    {"group": "DPF", "name": "dpf_temp", "label": "DPF", "icon": "temp", "cmd": "017C", "start": 1, "length": 2,
     "scale": 0.1, "offset": -40, "unit": "°C", "interval_s": 3,
     "range": [-40, 900],
     "candidates": ENGINE_PROFILES["vag-ea288"]["sensors"]["dpf_temp"],
     "labels": {"en": "DPF", "cs": "DPF"}, "titles": {"en": "DPF TEMP", "cs": "TEPLOTA DPF"},
     "note": "017C is the SAE DPF inlet temp; many VAG ECUs do not advertise it. 2211B2 is the UDS DPF inlet temp reported on EA288 (raw/10 - 273.1 C). 0178 exhaust temp is the last-resort fallback and still drives regen detection."},
    {"group": "DPF", "name": "egt1", "label": "EGT", "icon": "temp", "cmd": "0178", "start": 1, "length": 2,
     "scale": 0.1, "offset": -40, "unit": "°C", "interval_s": 3,
     "labels": {"en": "EGT", "cs": "Výfuk"}, "titles": {"en": "EXHAUST TEMP", "cs": "TEPLOTA VÝFUKU"}},
    {"group": "DPF", "name": "dpf_dp", "label": "DPF dP", "icon": "air", "cmd": "017A", "start": 1, "length": 2,
     "scale": 0.01, "unit": "kPa", "decimals": 2, "interval_s": 3,
     "verify": True, "labels": {"en": "DPF dP", "cs": "DPF dP"},
     "titles": {"en": "DPF DIFF PRESSURE", "cs": "TLAK. DIFERENCE DPF"},
     "note": "Community-reported as VAG DPF differential pressure, but SAE J1979 defines 017A as exhaust temp bank 1 sensor 3. Verify against a scan tool before trusting the scale; on some ECUs this really is a temperature."},
    {"group": "DPF", "name": "km_since_regen", "label": "km regen", "icon": "road", "cmd": "221ABA", "header": "7E0",
     "length": 2, "scale": 0.1, "unit": "km", "decimals": 1, "interval_s": 15,
     "range": [0, 100000],
     "candidates": ENGINE_PROFILES["vag-ea288"]["sensors"]["km_since_regen"],
     "verify": True, "labels": {"en": "km regen", "cs": "km od reg."},
     "titles": {"en": "KM SINCE LAST REGEN", "cs": "KM OD REGENERACE"}},
    {"group": "DPF", "name": "egt2", "label": "EGT2", "icon": "temp", "cmd": "0179", "start": 1, "length": 2,
     "scale": 0.1, "offset": -40, "unit": "°C", "interval_s": 3,
     "labels": {"en": "EGT2", "cs": "Výfuk 2"}, "titles": {"en": "EXHAUST TEMP 2", "cs": "TEPLOTA VÝFUKU 2"}},
    # Engine
    {"group": "Engine", "name": "rpm", "label": "RPM", "icon": "gauge", "cmd": "010C", "length": 2, "scale": 0.25,
     "unit": "", "interval_s": 2,
     "labels": {"en": "RPM", "cs": "Otáčky"}, "titles": {"en": "ENGINE SPEED", "cs": "OTÁČKY"}},
    {"group": "Engine", "name": "load", "label": "Load", "icon": "gauge", "cmd": "0104", "scale": 0.392157,
     "unit": "%", "interval_s": 2,
     "labels": {"en": "Load", "cs": "Zátěž"}, "titles": {"en": "ENGINE LOAD", "cs": "ZATÍŽENÍ MOTORU"}},
    {"group": "Engine", "name": "coolant", "label": "Cool", "icon": "temp", "cmd": "0105", "offset": -40,
     "unit": "°C", "interval_s": 5, "warn_above": 110,
     "labels": {"en": "Cool", "cs": "Chladivo"}, "titles": {"en": "COOLANT TEMP", "cs": "TEPLOTA CHLADIVA"}},
    {"group": "Engine", "name": "oil_temp", "label": "Oil", "icon": "oil", "cmd": "015C", "offset": -40,
     "unit": "°C", "interval_s": 5, "warn_above": 130,
     "labels": {"en": "Oil", "cs": "Olej"}, "titles": {"en": "OIL TEMP", "cs": "TEPLOTA OLEJE"}},
    {"group": "Engine", "name": "fuel_rate", "label": "Fuel", "icon": "oil", "cmd": "015E", "length": 2,
     "scale": 0.05, "unit": "l/h", "decimals": 1, "interval_s": 2,
     "labels": {"en": "Fuel", "cs": "Spotřeba"}, "titles": {"en": "FUEL RATE", "cs": "OKAMŽITÁ SPOTŘEBA"}},
    {"group": "Engine", "name": "pedal", "label": "Pedal", "icon": "gauge", "cmd": "0149", "scale": 0.392157,
     "unit": "%", "interval_s": 2,
     "labels": {"en": "Pedal", "cs": "Pedál"}, "titles": {"en": "ACCEL PEDAL", "cs": "PLYNOVÝ PEDÁL"}},
    {"group": "Engine", "name": "runtime", "label": "Run", "icon": "engine", "cmd": "011F", "length": 2,
     "scale": 0.0166667, "unit": "min", "interval_s": 30,
     "labels": {"en": "Run", "cs": "Běh"}, "titles": {"en": "RUN TIME", "cs": "DOBA BĚHU"}},
    # Air
    {"group": "Air", "name": "map", "label": "MAP", "icon": "air", "cmd": "010B", "unit": "kPa", "interval_s": 2,
     "labels": {"en": "MAP", "cs": "MAP"}, "titles": {"en": "MANIFOLD PRESSURE", "cs": "TLAK V SÁNÍ"}},
    {"group": "Air", "name": "baro", "label": "Baro", "icon": "air", "cmd": "0133", "unit": "kPa", "interval_s": 60,
     "labels": {"en": "Baro", "cs": "Baro"}, "titles": {"en": "BAROMETRIC", "cs": "ATMOSFÉRICKÝ TLAK"}},
    {"group": "Air", "name": "maf", "label": "MAF", "icon": "air", "cmd": "0110", "length": 2, "scale": 0.01,
     "unit": "g/s", "decimals": 1, "interval_s": 2,
     "labels": {"en": "MAF", "cs": "MAF"}, "titles": {"en": "AIR FLOW", "cs": "PRŮTOK VZDUCHU"}},
    {"group": "Air", "name": "intake_temp", "label": "Intake", "icon": "temp", "cmd": "010F", "offset": -40,
     "unit": "°C", "interval_s": 5,
     "labels": {"en": "Intake", "cs": "Sání"}, "titles": {"en": "INTAKE TEMP", "cs": "TEPLOTA SÁNÍ"}},
    {"group": "Air", "name": "ambient", "label": "Out", "icon": "temp", "cmd": "0146", "offset": -40,
     "unit": "°C", "interval_s": 30,
     "labels": {"en": "Out", "cs": "Venku"}, "titles": {"en": "OUTSIDE TEMP", "cs": "VENKOVNÍ TEPLOTA"}},
    # Electrical
    {"group": "Electrical", "name": "battery", "label": "Batt", "icon": "battery", "cmd": "ATRV", "unit": "V",
     "decimals": 1, "interval_s": 5, "warn_below": 12.0,
     "labels": {"en": "Batt", "cs": "Baterie"}, "titles": {"en": "BATTERY", "cs": "NAPĚTÍ BATERIE"}},
    {"group": "Electrical", "name": "ecu_volts", "label": "ECU V", "icon": "battery", "cmd": "0142", "length": 2,
     "scale": 0.001, "unit": "V", "decimals": 1, "interval_s": 5,
     "labels": {"en": "ECU V", "cs": "ŘJ V"}, "titles": {"en": "ECU VOLTAGE", "cs": "NAPĚTÍ ŘJ"}},
    # Trip
    {"group": "Trip", "name": "speed", "label": "Speed", "icon": "road", "cmd": "010D", "unit": "km/h",
     "interval_s": 2,
     "labels": {"en": "Speed", "cs": "Rychlost"}, "titles": {"en": "SPEED", "cs": "RYCHLOST"}},
    {"group": "Trip", "name": "fuel_level", "label": "Tank", "icon": "oil", "cmd": "012F", "scale": 0.392157,
     "unit": "%", "interval_s": 30,
     "labels": {"en": "Tank", "cs": "Nádrž"}, "titles": {"en": "FUEL LEVEL", "cs": "PALIVO V NÁDRŽI"}},
    {"group": "Trip", "name": "dist_clear", "label": "km DTC", "icon": "road", "cmd": "0131", "length": 2,
     "unit": "km", "interval_s": 60,
     "labels": {"en": "km DTC", "cs": "km DTC"}, "titles": {"en": "KM SINCE DTC CLEAR", "cs": "KM OD SMAZÁNÍ CHYB"}},
]

STATS_I18N = {
    "stat_km_since": {"labels": {"en": "km regen", "cs": "km od reg"},
                      "titles": {"en": "KM SINCE REGEN", "cs": "KM OD REGENERACE"}},
    "stat_h_since": {"labels": {"en": "h regen", "cs": "h od reg"},
                     "titles": {"en": "HOURS SINCE REGEN", "cs": "HODIN OD REGENERACE"}},
    "stat_last_min": {"labels": {"en": "Last", "cs": "Délka"},
                      "titles": {"en": "LAST REGEN", "cs": "DÉLKA REGENERACE"}},
    "stat_avg_min": {"labels": {"en": "Avg", "cs": "Průměr"},
                     "titles": {"en": "AVG REGEN", "cs": "PRŮMĚRNÁ DÉLKA"}},
    "stat_count": {"labels": {"en": "Count", "cs": "Počet"},
                   "titles": {"en": "REGEN COUNT", "cs": "POČET REGENERACÍ"}},
    "stat_start_g": {"labels": {"en": "Start g", "cs": "Start g"},
                     "titles": {"en": "REGEN START LOAD", "cs": "REGENERACE ZAČÍNÁ PŘI"}},
}

# Also recognize legacy v1.2.1 Czech labels on shipped stats sensors so existing configs translate seamlessly.
_LEGACY_LABELS = {
    "stat_km_since": {"km od reg"},
    "stat_h_since": {"h od reg"},
    "stat_last_min": {"délka"},
    "stat_avg_min": {"průměr"},
    "stat_count": {"počet"},
}

SENSOR_I18N = {
    **{p["name"]: {"labels": p["labels"], "titles": p["titles"]} for p in LIBRARY},
    **STATS_I18N,
}


def sensor_label(pid: dict, lang: str = "en") -> str:
    """Localized short label for built-in sensors when uncustomized, else preserve user text."""
    entry = SENSOR_I18N.get(pid["name"])
    raw = pid.get("label") or ""
    if entry:
        known = {v.lower() for v in entry["labels"].values()} | _LEGACY_LABELS.get(pid["name"], set())
        if not raw or raw.lower() in known:
            return entry["labels"].get(lang, entry["labels"]["en"])
    return raw or pid["name"]


def sensor_title(pid: dict, lang: str = "en") -> str:
    """Localized focus-screen title for built-in sensors when uncustomized, else preserve user text."""
    entry = SENSOR_I18N.get(pid["name"])
    raw = pid.get("title") or ""
    if entry:
        known = {v.lower() for v in entry["titles"].values()}
        if not raw or raw.lower() in known:
            return entry["titles"].get(lang, entry["titles"]["en"])
    return raw or sensor_label(pid, lang)
