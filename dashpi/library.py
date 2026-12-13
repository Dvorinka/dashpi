"""Sensors you can add with one tap from the phone. Standard SAE J1979 mode 01 unless marked verify.

`verify: True` = community-reported VAG data ID or uncertain scaling. Check against VCDS/OBDeleven
before trusting it. Titles are the long names used on focus screens, per display language.
"""

LIBRARY = [
    # DPF
    {"group": "DPF", "name": "soot_calc", "label": "Soot", "icon": "dpf", "cmd": "22114F", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20, "warn_above": 18,
     "verify": True, "titles": {"cs": "ZAPLNĚNÍ DPF", "en": "DPF SOOT LOAD"}},
    {"group": "DPF", "name": "soot_meas", "label": "Soot m", "icon": "dpf", "cmd": "22208C", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20,
     "verify": True, "titles": {"cs": "SAZE MĚŘENÉ", "en": "SOOT MEASURED"}},
    {"group": "DPF", "name": "soot_alt", "label": "Soot b", "icon": "dpf", "cmd": "22208B", "header": "7E0",
     "length": 2, "scale": 0.01, "unit": "g", "decimals": 2, "interval_s": 5, "bar_max": 20,
     "verify": True, "titles": {"cs": "SAZE (ALT.)", "en": "SOOT (ALT)"}},
    {"group": "DPF", "name": "regen_time", "label": "Regen", "icon": "flame", "cmd": "22207D", "header": "7E0",
     "length": 2, "unit": "s", "interval_s": 5,
     "verify": True, "titles": {"cs": "DÉLKA REGENERACE", "en": "REGEN DURATION"}},
    {"group": "DPF", "name": "dpf_temp", "label": "DPF", "icon": "temp", "cmd": "017C", "start": 1, "length": 2,
     "scale": 0.1, "offset": -40, "unit": "°C", "interval_s": 3, "titles": {"cs": "TEPLOTA DPF", "en": "DPF TEMP"}},
    {"group": "DPF", "name": "egt1", "label": "EGT", "icon": "temp", "cmd": "0178", "start": 1, "length": 2,
     "scale": 0.1, "offset": -40, "unit": "°C", "interval_s": 3, "titles": {"cs": "TEPLOTA VÝFUKU", "en": "EXHAUST TEMP"}},
    {"group": "DPF", "name": "dpf_dp", "label": "DPF dP", "icon": "air", "cmd": "017A", "start": 1, "length": 2,
     "scale": 0.01, "unit": "kPa", "decimals": 2, "interval_s": 3,
     "verify": True, "titles": {"cs": "TLAK. DIFERENCE DPF", "en": "DPF DIFF PRESSURE"}},
    # Engine
    {"group": "Engine", "name": "rpm", "label": "RPM", "icon": "gauge", "cmd": "010C", "length": 2, "scale": 0.25,
     "unit": "", "interval_s": 2, "titles": {"cs": "OTÁČKY", "en": "ENGINE SPEED"}},
    {"group": "Engine", "name": "load", "label": "Load", "icon": "gauge", "cmd": "0104", "scale": 0.392157,
     "unit": "%", "interval_s": 2, "titles": {"cs": "ZATÍŽENÍ MOTORU", "en": "ENGINE LOAD"}},
    {"group": "Engine", "name": "coolant", "label": "Cool", "icon": "temp", "cmd": "0105", "offset": -40,
     "unit": "°C", "interval_s": 5, "warn_above": 110, "titles": {"cs": "TEPLOTA CHLADIVA", "en": "COOLANT TEMP"}},
    {"group": "Engine", "name": "oil_temp", "label": "Oil", "icon": "oil", "cmd": "015C", "offset": -40,
     "unit": "°C", "interval_s": 5, "warn_above": 130, "titles": {"cs": "TEPLOTA OLEJE", "en": "OIL TEMP"}},
    {"group": "Engine", "name": "fuel_rate", "label": "Fuel", "icon": "oil", "cmd": "015E", "length": 2,
     "scale": 0.05, "unit": "l/h", "decimals": 1, "interval_s": 2, "titles": {"cs": "OKAMŽITÁ SPOTŘEBA", "en": "FUEL RATE"}},
    {"group": "Engine", "name": "pedal", "label": "Pedal", "icon": "gauge", "cmd": "0149", "scale": 0.392157,
     "unit": "%", "interval_s": 2, "titles": {"cs": "PLYNOVÝ PEDÁL", "en": "ACCEL PEDAL"}},
    {"group": "Engine", "name": "runtime", "label": "Run", "icon": "engine", "cmd": "011F", "length": 2,
     "scale": 0.0166667, "unit": "min", "interval_s": 30, "titles": {"cs": "DOBA BĚHU", "en": "RUN TIME"}},
    # Air
    {"group": "Air", "name": "map", "label": "MAP", "icon": "air", "cmd": "010B", "unit": "kPa", "interval_s": 2,
     "titles": {"cs": "TLAK V SÁNÍ", "en": "MANIFOLD PRESSURE"}},
    {"group": "Air", "name": "baro", "label": "Baro", "icon": "air", "cmd": "0133", "unit": "kPa", "interval_s": 60,
     "titles": {"cs": "ATMOSFÉRICKÝ TLAK", "en": "BAROMETRIC"}},
    {"group": "Air", "name": "maf", "label": "MAF", "icon": "air", "cmd": "0110", "length": 2, "scale": 0.01,
     "unit": "g/s", "decimals": 1, "interval_s": 2, "titles": {"cs": "PRŮTOK VZDUCHU", "en": "AIR FLOW"}},
    {"group": "Air", "name": "intake_temp", "label": "Intake", "icon": "temp", "cmd": "010F", "offset": -40,
     "unit": "°C", "interval_s": 5, "titles": {"cs": "TEPLOTA SÁNÍ", "en": "INTAKE TEMP"}},
    {"group": "Air", "name": "ambient", "label": "Out", "icon": "temp", "cmd": "0146", "offset": -40,
     "unit": "°C", "interval_s": 30, "titles": {"cs": "VENKOVNÍ TEPLOTA", "en": "OUTSIDE TEMP"}},
    # Electrical
    {"group": "Electrical", "name": "battery", "label": "Batt", "icon": "battery", "cmd": "ATRV", "unit": "V",
     "decimals": 1, "interval_s": 5, "warn_below": 12.0, "titles": {"cs": "NAPĚTÍ BATERIE", "en": "BATTERY"}},
    {"group": "Electrical", "name": "ecu_volts", "label": "ECU V", "icon": "battery", "cmd": "0142", "length": 2,
     "scale": 0.001, "unit": "V", "decimals": 1, "interval_s": 5, "titles": {"cs": "NAPĚTÍ ŘJ", "en": "ECU VOLTAGE"}},
    # Trip
    {"group": "Trip", "name": "speed", "label": "Speed", "icon": "road", "cmd": "010D", "unit": "km/h",
     "interval_s": 2, "titles": {"cs": "RYCHLOST", "en": "SPEED"}},
    {"group": "Trip", "name": "fuel_level", "label": "Tank", "icon": "oil", "cmd": "012F", "scale": 0.392157,
     "unit": "%", "interval_s": 30, "titles": {"cs": "PALIVO V NÁDRŽI", "en": "FUEL LEVEL"}},
    {"group": "Trip", "name": "dist_clear", "label": "km DTC", "icon": "road", "cmd": "0131", "length": 2,
     "unit": "km", "interval_s": 60, "titles": {"cs": "KM OD SMAZÁNÍ CHYB", "en": "KM SINCE DTC CLEAR"}},
]
