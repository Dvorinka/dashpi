import copy
import json
import logging
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw, ImageStat

from dashpi.__main__ import expand
from dashpi.bt import OBD_NAME, BleLink, Candidate, LinkError, RfcommLink, env_summary, pick_chars, rank
from dashpi.config import load_config, scan_cmds, validate
from dashpi.elm327 import EcuOffline, Elm327, parse_response, parse_supported, parse_volts
from dashpi.icons import ICONS, draw_icon, icon_png
from dashpi.led import Led, state_for
from dashpi.library import LIBRARY, SENSOR_I18N, sensor_label, sensor_title
from dashpi.logs import SafeRotatingFileHandler, ensure_ring, write_diagnostics
from dashpi.poller import BACKGROUND_MIN_S, Poller, decode
from dashpi.render import is_alert, regen_active, render, title_of
from dashpi.sim import SUPPORTED, Simulator, bitmap, encode

CONFIG = Path(__file__).resolve().parent.parent / "config.json"


def cfg():
    return load_config(str(CONFIG))


class ParseResponse(unittest.TestCase):
    def test_frames(self):
        self.assertEqual(parse_response("010C", "410C1AF8\r\r>"), bytes([0x1A, 0xF8]))
        self.assertEqual(parse_response("0105", "SEARCHING...\r41 05 7B \r\r>"), bytes([0x7B]))
        self.assertEqual(parse_response("22114F", "00A\r0:62114F01020304\r1:05060708\r\r>"), bytes(range(1, 9)))

    def test_no_data_negative_and_bus_down(self):
        self.assertIsNone(parse_response("22114F", "NO DATA\r\r>"))
        self.assertIsNone(parse_response("22114F", "7F2231\r\r>"))
        for text in ("UNABLE TO CONNECT\r\r>", "CAN ERROR\r\r>"):
            with self.assertRaises(EcuOffline):
                parse_response("010C", text)

    def test_volts_and_supported(self):
        self.assertEqual(parse_volts("12.6V\r\r>"), 12.6)
        self.assertEqual(parse_supported(0, bytes([0x80, 0, 0, 0x01])), {0x01, 0x20})
        self.assertEqual(parse_supported(0, bitmap(0, SUPPORTED)) & SUPPORTED, {p for p in SUPPORTED if p <= 0x20})


class FakeLink:
    """Scripted ELM: answers AT setup with OK, OBD with canned replies, '?' for count suffixes if told to."""

    kind = "ble"

    def __init__(self, banner="ELM327 v1.5", counts=True):
        self.banner, self.counts, self.sent = banner, counts, []

    def open(self):
        pass

    def close(self):
        pass

    def transact(self, cmd, timeout):
        self.sent.append(cmd)
        if cmd == "ATZ":
            return f"\r\r{self.banner}\r\r>"
        if cmd == "ATI":
            return f"{self.banner}\r>"
        if cmd.startswith("AT"):
            return "OK\r\r>"
        if cmd == "010C1":
            return "410C1AF8\r\r>" if self.counts else "?\r\r>"
        if cmd == "010C":
            return "410C1AF8\r\r>"
        return "NO DATA\r\r>"


class ElmProtocol(unittest.TestCase):
    def test_single_reply_suffix_and_fallback(self):
        link = FakeLink()
        elm = Elm327(lambda: link)
        elm.connect()
        self.assertEqual(elm.query("7E0", "010C"), bytes([0x1A, 0xF8]))
        self.assertIn("010C1", link.sent)
        self.assertIn("ATCRA7E8", link.sent)

        old = FakeLink(counts=False)
        elm = Elm327(lambda: old)
        elm.connect()
        self.assertEqual(elm.query("7E0", "010C"), bytes([0x1A, 0xF8]))
        self.assertEqual(elm.query("7E0", "010C"), bytes([0x1A, 0xF8]))
        self.assertEqual(old.sent.count("010C1"), 1)  # fallback remembered

    def test_rejects_non_elm(self):
        with self.assertRaises(LinkError):
            Elm327(lambda: FakeLink(banner="Galaxy Buds")).connect()

    def test_does_not_double_open_already_open_link(self):
        class TrackedLink(FakeLink):
            def __init__(self, is_open):
                super().__init__()
                self.is_open = is_open
                self.open_calls = 0

            def open(self):
                self.open_calls += 1
                self.is_open = True

        already_open = TrackedLink(is_open=True)
        Elm327(lambda: already_open).connect()
        self.assertEqual(already_open.open_calls, 0)

        closed = TrackedLink(is_open=False)
        Elm327(lambda: closed).connect()
        self.assertEqual(closed.open_calls, 1)

    def test_atat1_failure_is_nonfatal_and_compact_question_fallback(self):
        class FlakyAtLink(FakeLink):
            def transact(self, cmd, timeout):
                self.sent.append(cmd)
                if cmd == "ATZ":
                    return "\r\rELM327 v2.1\r>"
                if cmd == "ATAT1":
                    return "?\r>"
                if cmd.startswith("AT"):
                    return "OK\r>"
                if cmd == "010C1":
                    return "?>"  # no space before prompt
                if cmd == "010C":
                    return "410C1AF8\r>"
                return "NO DATA\r>"

        link = FlakyAtLink()
        elm = Elm327(lambda: link)
        elm.connect()
        self.assertEqual(elm.query("7E0", "010C"), bytes([0x1A, 0xF8]))
        self.assertEqual(link.sent.count("010C1"), 1)

    def test_version_falls_back_to_ati(self):
        class QuietAtzLink(FakeLink):
            def transact(self, cmd, timeout):
                self.sent.append(cmd)
                if cmd == "ATZ":
                    return "\r\r>"
                if cmd == "ATI":
                    return "ELM327 v1.5\r>"
                if cmd.startswith("AT"):
                    return "OK\r>"
                return "NO DATA\r>"

        elm = Elm327(lambda: QuietAtzLink())
        elm.connect()
        self.assertEqual(elm.version, "ELM327 v1.5")


def char(uuid, *props):
    return NS(uuid=uuid, properties=list(props))


class Bluetooth(unittest.TestCase):
    def test_pick_known_uart_service(self):
        services = [
            NS(uuid="00001800-0000-1000-8000-00805f9b34fb", characteristics=[char("2a00", "read", "write", "notify")]),
            NS(uuid="0000abcd-0000-1000-8000-00805f9b34fb", characteristics=[char("x1", "notify"), char("x2", "write")]),
            NS(uuid="0000fff0-0000-1000-8000-00805f9b34fb", characteristics=[char("fff1", "notify"), char("fff2", "write-without-response", "write")]),
        ]
        write, notify, response = pick_chars(services)
        self.assertEqual((write.uuid, notify.uuid, response), ("fff2", "fff1", False))

    def test_pick_generic_and_fail(self):
        svc = NS(uuid="0000abcd-0000-1000-8000-00805f9b34fb", characteristics=[char("x", "notify", "write")])
        write, notify, response = pick_chars([svc])
        self.assertEqual((write.uuid, response), ("x", True))
        with self.assertRaises(LinkError):
            pick_chars([NS(uuid="0000180a-0000-1000-8000-00805f9b34fb", characteristics=[char("y", "read")])])

    def test_rank(self):
        a = Candidate("Speaker", "A", "ble", -40, False, False)
        b = Candidate("OBDII", "B", "classic", -80, False, True)
        c = Candidate("Vgate iCar Pro", "C", "ble", -60, False, True)
        d = Candidate("OBDII", "D", "classic", -90, True, True)
        self.assertEqual([x.address for x in rank([a, b, c, d])], ["D", "C", "B", "A"])

    def test_obd_name_and_link_state(self):
        for hit in ("Viecar", "IOS-Vlink", "VEEPEAK", "OBDLink MX+", "KONNWEI"):
            self.assertIsNotNone(OBD_NAME.search(hit), hit)
        self.assertIsNone(OBD_NAME.search("JBL Charge 5"))
        self.assertFalse(RfcommLink("10:21:3E:4F:F6:07").is_open)
        self.assertFalse(BleLink("10:21:3E:4F:F6:07").is_open)
        s = env_summary()
        self.assertIn("af_bt=", s)
        self.assertIn("bleak=", s)
        self.assertIn("dbus_fast=", s)


class Validation(unittest.TestCase):
    def bad(self, mutate):
        c = cfg()
        mutate(c)
        with self.assertRaises(ValueError):
            validate(c)

    def test_read_only(self):
        for cmd in ("2E114F00", "1101", "3101FF00", "1003", "ATSP0"):
            self.bad(lambda c, cmd=cmd: c["pids"][0].update(cmd=cmd))

    def test_shapes(self):
        self.bad(lambda c: c["pids"][0].update(scale="1"))
        self.bad(lambda c: c["pids"][0].update(icon="nope"))
        self.bad(lambda c: c["screens"].append({"type": "focus", "pid": "ghost"}))
        self.bad(lambda c: c["screens"].append({"type": "tiles", "main": []}))
        self.bad(lambda c: c["display"].update(screen=5))
        self.bad(lambda c: c["display"].update(language="de"))
        self.bad(lambda c: c["bluetooth"].update(mac="not-a-mac"))

    def test_library_entries_are_valid(self):
        c = cfg()
        c["pids"] = [copy.deepcopy(p) for p in LIBRARY]
        c["screens"] = [{"type": "focus", "pid": "soot_calc"}]
        validate(c)
        self.assertEqual(len({p["name"] for p in LIBRARY}), len(LIBRARY))


class Pipeline(unittest.TestCase):
    def test_decode_roundtrip(self):
        self.assertEqual(decode({"length": 2, "scale": 0.25}, bytes([0x1A, 0xF8])), 1726.0)
        dpf = {"start": 1, "length": 2, "scale": 0.1, "offset": -40}
        self.assertAlmostEqual(decode(dpf, encode(dpf, 612.3)), 612.3, places=5)
        self.assertEqual(expand("221100-1102"), ["221100", "221101", "221102"])

    def test_supported_detection_skips_missing_pids(self):
        c = cfg()
        c["pids"] += [p for p in LIBRARY if p["name"] == "oil_temp"]
        sim = Simulator(c["pids"], drop_every=0)
        sim.connect()
        poller = Poller(sim, c["pids"], "7E0")
        poller.all_fast = True
        for t in range(0, 12, 2):
            poller.tick(float(t))
        self.assertIn(0x0C, poller.supported)
        self.assertEqual(poller.snapshot(12.0, True, True)["health"]["oil_temp"], "unsupported")

    def test_background_sensors_poll_slower(self):
        c = cfg()
        sim = Simulator(c["pids"], drop_every=0)
        sim.connect()
        poller = Poller(sim, c["pids"], "7E0")
        poller.focus = {"soot_calc"}
        poller.tick(0.0)
        self.assertEqual(poller.next_due["soot_calc"], 3.0)
        self.assertGreaterEqual(poller.next_due["rpm"], BACKGROUND_MIN_S)

    def test_render_every_screen_state_size_language(self):
        c = cfg()
        values = {"soot_calc": 19.2, "dpf_temp": 612, "coolant": 92, "rpm": 2150, "battery": 11.6}
        self.assertTrue(regen_active(values, c["regen"]))
        self.assertTrue(is_alert(c["pids"][0], 19.2))
        for lang in ("cs", "en"):
            c["display"]["language"] = lang
            for size in ((250, 122), (296, 152)):
                for screen in range(len(c["screens"])):
                    for status in ("LIVE", "SIM", "NO LINK", "ECU OFF", "WAIT", "SEARCHING"):
                        snap = {"status": status, "values": values, "last": values}
                        img = render(snap, c, size, screen)
                        self.assertEqual((img.size, img.mode), (size, "1"))

    def test_icons(self):
        d = ImageDraw.Draw(Image.new("1", (40, 40), 255))
        for name in ICONS:
            draw_icon(d, name, 2, 2, 30, 0)
            self.assertTrue(icon_png(name).startswith(b"\x89PNG"))


class ScanValidation(unittest.TestCase):
    def test_expand_and_cap(self):
        self.assertEqual(scan_cmds("22114F"), ["22114F"])
        self.assertEqual(len(scan_cmds("221100-11FF")), 256)
        with self.assertRaises(ValueError):
            scan_cmds("221000-2212FF")  # over the 256 cap
        with self.assertRaises(ValueError):
            scan_cmds("2E1100-2E11FF")  # write service refused even inside a range
        with self.assertRaises(ValueError):
            scan_cmds("junk")


class Hysteresis(unittest.TestCase):
    RULE = {"temp_pid": "dpf_temp", "temp_c": 500}

    def test_band_holds_state(self):
        self.assertFalse(regen_active({"dpf_temp": 480}, self.RULE))
        self.assertTrue(regen_active({"dpf_temp": 510}, self.RULE))
        self.assertTrue(regen_active({"dpf_temp": 470}, self.RULE, prev=True))   # inside the band: held
        self.assertFalse(regen_active({"dpf_temp": 470}, self.RULE, prev=False))  # never started
        self.assertFalse(regen_active({"dpf_temp": 440}, self.RULE, prev=True))  # below the band: over

    def test_custom_off_threshold(self):
        rule = {"temp_pid": "dpf_temp", "temp_c": 500, "temp_off_c": 460}
        self.assertTrue(regen_active({"dpf_temp": 465}, rule, prev=True))
        self.assertFalse(regen_active({"dpf_temp": 455}, rule, prev=True))

    def test_explicit_pid_ignores_hysteresis(self):
        rule = {"pid": "regen_active", "temp_pid": "dpf_temp", "temp_c": 500}
        self.assertTrue(regen_active({"regen_active": 1.0, "dpf_temp": 100}, rule, prev=False))

    def test_validation_accepts_temp_off(self):
        c = cfg()
        c["regen"]["temp_off_c"] = 450
        c["regen"]["soot_pid"] = "soot_calc"
        validate(c)
        with self.assertRaises(ValueError):
            c["regen"]["temp_off_c"] = 2000
            validate(c)


class SimDuplicateCmd(unittest.TestCase):
    def test_known_value_wins_over_duplicate(self):
        sim = Simulator([], drop_every=0)
        pair = [{"cmd": "22114F", "name": "custom_1", "length": 2}, {"cmd": "22114F", "name": "soot_calc", "length": 2}]
        for order in (pair, list(reversed(pair))):
            sim.configure(order)
            sim.connect()
            self.assertIsNotNone(sim.query("7E0", "22114F"))
            sim.close()


class OnboardLed(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        d = Path(self.root) / "ACT"
        d.mkdir()
        (d / "brightness").write_text("0")
        (d / "trigger").write_text("mmc0")
        self.d = d

    def test_modes_and_trigger_release(self):
        led = Led(root=self.root)
        led.set_mode("off")
        led.tick(1.0)
        self.assertEqual(self.d.joinpath("trigger").read_text(), "none")  # released from mmc0
        self.assertEqual(self.d.joinpath("brightness").read_text(), "0")
        led.set_mode("on")
        led.tick(1.1)
        self.assertEqual(self.d.joinpath("brightness").read_text(), "1")

    def test_status_states_and_blink(self):
        led = Led(root=self.root)
        led.set_mode("status")
        led.state = "solid"
        led.tick(1.0)
        self.assertEqual(self.d.joinpath("brightness").read_text(), "1")
        led.state = "off"
        led.tick(1.1)
        self.assertEqual(self.d.joinpath("brightness").read_text(), "0")
        led.state = "fast"
        seen = set()
        for i in range(10):  # 0.15 s half-phase: over 1.5 s both phases must appear
            led.tick(1.2 + i * 0.15)
            seen.add(self.d.joinpath("brightness").read_text())
        self.assertEqual(seen, {"0", "1"})

    def test_sd_mode_never_touches_files(self):
        led = Led(root=self.root)
        led.set_mode("sd")
        led.tick(1.0)
        self.assertEqual(self.d.joinpath("trigger").read_text(), "mmc0")

    def test_close_restores_kernel_trigger(self):
        led = Led(root=self.root)
        led.set_mode("status")
        led.tick(1.0)
        led.close()
        self.assertEqual(self.d.joinpath("trigger").read_text(), "mmc0")

    def test_missing_led_is_noop(self):
        led = Led(root=tempfile.mkdtemp())
        led.set_mode("status")
        led.tick(1.0)  # must not raise
        led.close()

    def test_state_for(self):
        self.assertEqual(state_for("LIVE", True), "fast")
        self.assertEqual(state_for("SIM", False), "solid")
        self.assertEqual(state_for("SEARCHING", False), "slow")
        self.assertEqual(state_for("NO LINK", False), "off")
        self.assertEqual(state_for("ECU OFF", False), "off")

    def test_switching_to_sd_restores_trigger_and_noop_set_mode(self):
        led = Led(root=self.root)
        led.set_mode("on")
        led.tick(1.0)
        self.assertEqual((self.d / "trigger").read_text(), "none")
        self.assertEqual((self.d / "brightness").read_text(), "1")
        # Calling set_mode("on") again must be a no-op (no trigger rewrite).
        (self.d / "trigger").write_text("sentinel")
        led.set_mode("on")
        self.assertEqual((self.d / "trigger").read_text(), "sentinel")
        # Switching back to sd restores mmc0 immediately.
        led.set_mode("sd")
        self.assertEqual((self.d / "trigger").read_text(), "mmc0")


class Rotation(unittest.TestCase):
    def test_all_rotations_validate(self):
        for deg in (0, 90, 180, 270):
            c = cfg()
            c["display"]["rotate"] = deg
            validate(c)
        c = cfg()
        c["display"]["rotate"] = 45
        with self.assertRaises(ValueError):
            validate(c)

    def test_portrait_renders_all_screens_states(self):
        c = cfg()
        values = {"soot_calc": 14.2, "dpf_temp": 410, "battery": 13.9, "coolant": 88, "rpm": 1900,
                  "stat_km_since": 120, "stat_h_since": 2.1, "stat_last_min": 11.0,
                  "stat_avg_min": 12.0, "stat_count": 4, "stat_start_g": 17.0}
        for status in ("LIVE", "SIM", "NO LINK", "ECU OFF", "WAIT", "SEARCHING"):
            for screen in range(len(c["screens"])):
                snap = {"status": status, "values": values, "last": values}
                img = render(snap, c, (122, 250), screen)
                self.assertEqual((img.size, img.mode), ((122, 250), "1"))

    def test_led_config_validation(self):
        c = cfg()
        c["led"] = {"mode": "blinkenlights"}
        with self.assertRaises(ValueError):
            validate(c)
        c["led"] = {"mode": "status"}
        validate(c)

    def test_epd_display_rotation_all_four_angles(self):
        from dashpi.display import EpdDisplay

        def make_epd(pw, ph):
            seen = []

            class FakeEPD:
                width, height = pw, ph

                def init(self):
                    pass

                def Clear(self, _color=0xFF):
                    pass

                def getbuffer(self, img):
                    imw, imh = img.size
                    if (imw, imh) == (self.height, self.width):
                        img = img.rotate(90, expand=True)
                    img = img.convert("1")
                    seen.append(img.copy())
                    return b"\xff" * ((self.width // 8 + (1 if self.width % 8 else 0)) * self.height)

                def displayPartBaseImage(self, _buf):
                    pass

                def displayPartial(self, _buf):
                    pass

                def sleep(self):
                    pass

            return FakeEPD, seen

        for pw, ph in ((122, 250), (400, 300)):
            epd_cls, seen = make_epd(pw, ph)
            pkg = NS(__path__=[])
            mod = NS(EPD=epd_cls)
            with patch.dict(sys.modules, {"waveshare_epd": pkg, "waveshare_epd.fake_epd": mod}):
                disp = EpdDisplay("fake_epd")
                bboxes = set()
                for deg in (0, 90, 180, 270):
                    disp.rotate = deg
                    expected = (min(pw, ph), max(pw, ph)) if deg in (90, 270) else (max(pw, ph), min(pw, ph))
                    self.assertEqual(disp.size, expected)
                    img = Image.new("1", disp.size, 255)
                    ImageDraw.Draw(img).rectangle((0, 0, 18, 8), fill=0)  # distinct non-square top-left marker
                    disp.show(img)
                    got = seen[-1]
                    self.assertEqual(got.size, (pw, ph))
                    bboxes.add(ImageChops.invert(got).getbbox())
                self.assertEqual(len(bboxes), 4, f"expected 4 distinct rotated orientations for {(pw, ph)}")

    def test_apply_rotate_triggers_full_refresh_and_updates_size(self):
        from dashpi.app import App

        class SpyDisplay:
            def __init__(self):
                self.rotate = 0
                self.calls = []

            @property
            def size(self):
                return (122, 250) if self.rotate in (90, 270) else (250, 122)

            def show(self, img, full=False):
                self.calls.append((img.size, full))

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            c = cfg()
            p.write_text(json.dumps(c))
            spy = SpyDisplay()
            app = App(c, str(p), sim=True, sim_at=100, display=spy, web=False)
            try:
                app._draw(1.0)  # NO LINK initial frame
                for idx, deg in enumerate((90, 270, 180, 0), start=2):
                    c_next = copy.deepcopy(app.cfg)
                    c_next["display"]["rotate"] = deg
                    app._apply(c_next)
                    app._draw(float(idx))
                self.assertEqual(
                    spy.calls,
                    [((250, 122), True), ((122, 250), True), ((122, 250), True), ((250, 122), True), ((250, 122), True)],
                )
            finally:
                app.source.close()


class AppWithWeb(unittest.TestCase):
    """The real main loop in sim mode, its web server on an ephemeral port."""

    def setUp(self):
        from dashpi.app import App
        from dashpi.display import PngDisplay

        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "config.json"
        c = json.loads(CONFIG.read_text())
        c["web"]["port"] = 0
        c["web"]["host"] = "127.0.0.1"
        self.path.write_text(json.dumps(c, ensure_ascii=False))
        c = load_config(str(self.path))
        self.app = App(c, str(self.path), sim=True, sim_at=262, display=PngDisplay(str(self.tmp / "p.png"), (250, 122)), web=True)
        self.app.source.drop_every = 0
        self.port = self.app.server.server_address[1]
        self.stop = threading.Event()

        def loop():
            while not self.stop.is_set():
                self.app.step()
                time.sleep(0.02)

        threading.Thread(target=loop, daemon=True).start()
        time.sleep(0.4)

    def tearDown(self):
        self.stop.set()
        self.app.server.shutdown()
        self.app.server.server_close()
        time.sleep(0.05)
        shutil.rmtree(self.tmp)

    def call(self, method, path, body=None, ctype="application/json", timeout=10):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers={"Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_state_regen_switches_to_dpf_screen(self):
        self.app.cfg["display"]["screen"] = 1
        s = {}
        for _ in range(40):  # regen start is debounced (10s of sustained high temp)
            status, s = self.call("GET", "/api/state")
            if s.get("regen"):
                break
            time.sleep(0.5)
        self.assertEqual(s["status"], "SIM")
        self.assertTrue(s["regen"])
        self.assertEqual(s["screen"], 0)  # regen_screen wins over the selected screen
        self.assertTrue(s["supported"])

    def test_led_edit_roundtrip(self):
        status, body = self.call("PUT", "/api/config", {"led": {"mode": "off"}})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.path.read_text())["led"]["mode"], "off")
        self.assertEqual(self.call("PUT", "/api/config", {"led": {"mode": "bogus"}})[0], 400)

    def test_config_edit_applies_and_persists(self):
        _, body = self.call("GET", "/api/config")
        screens = body["config"]["screens"]
        screens.append({"type": "focus", "pid": "coolant", "sub": []})
        status, _ = self.call("PUT", "/api/config", {"screens": screens, "display": {"screen": 2, "language": "cs"}})
        self.assertEqual(status, 200)
        saved = json.loads(self.path.read_text())
        self.assertEqual((len(saved["screens"]), saved["display"]["language"]), (4, "cs"))
        time.sleep(0.3)
        self.assertEqual(len(self.app.cfg["screens"]), 4)

    def test_language_switch_updates_library_and_live_items(self):
        status, lib = self.call("GET", "/api/library")
        self.assertEqual(status, 200)
        self.assertIn("soot_calc", lib["sensor_i18n"])
        self.assertIn("stat_count", lib["sensor_i18n"])

        def labels():
            return {it["name"]: it["label"] for it in self.call("GET", "/api/state")[1]["items"]}

        cur = labels()
        self.assertEqual((cur["soot_calc"], cur["stat_count"]), ("Soot", "Count"))

        self.assertEqual(self.call("PUT", "/api/config", {"display": {"language": "cs"}})[0], 200)
        for _ in range(30):
            time.sleep(0.1)
            cur = labels()
            if cur.get("soot_calc") == "Saze":
                break
        self.assertEqual((cur["soot_calc"], cur["stat_count"]), ("Saze", "Počet"))

        self.assertEqual(self.call("PUT", "/api/config", {"display": {"language": "en"}})[0], 200)
        for _ in range(30):
            time.sleep(0.1)
            cur = labels()
            if cur.get("soot_calc") == "Soot":
                break
        self.assertEqual((cur["soot_calc"], cur["stat_count"]), ("Soot", "Count"))

    def test_invert_edit_roundtrip_and_frame_flip(self):
        def frame_mean():
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/frame.png", timeout=5) as r:
                im = Image.open(BytesIO(r.read()))
                return ImageStat.Stat(im).mean[0]

        before = frame_mean()
        self.assertGreater(before, 128)
        status, _ = self.call("PUT", "/api/config", {"display": {"invert": True}})
        self.assertEqual(status, 200)
        self.assertIs(json.loads(self.path.read_text())["display"]["invert"], True)
        after = before
        for _ in range(30):
            time.sleep(0.1)
            after = frame_mean()
            if after < 128:
                break
        self.assertLess(after, 128)
        self.assertEqual(self.call("PUT", "/api/config", {"display": {"invert": "yes"}})[0], 400)

    def test_rejections(self):
        self.assertEqual(self.call("PUT", "/api/config", {"screens": []})[0], 400)
        self.assertEqual(self.call("PUT", "/api/config", {"units": {}}, ctype="text/plain")[0], 415)
        self.assertEqual(self.call("POST", "/api/probe", {"header": "7E0", "cmd": "2E114F00"})[0], 400)
        self.assertEqual(self.call("POST", "/api/adapter", {"address": "nope"})[0], 400)

    def test_probe_scan_and_adapter_choice(self):
        status, body = self.call("POST", "/api/probe", {"header": "7e0", "cmd": "22114f"})
        self.assertEqual((status, len(body["hex"].split())), (200, 2))
        _, body = self.call("POST", "/api/adapter/scan", {})
        self.assertEqual(body["adapters"][0]["name"], "Vgate iCar Pro (sim)")
        status, _ = self.call("POST", "/api/adapter", {"address": "11:22:33:44:55:66", "kind": "classic", "name": "OBDII"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.path.read_text())["bluetooth"]["mac"], "11:22:33:44:55:66")

    def test_pidscan_flow(self):
        status, body = self.call("POST", "/api/pidscan", {"header": "7E0", "range": "22114C-221151"})
        self.assertEqual((status, body.get("total")), (200, 6))
        self.assertEqual(self.call("POST", "/api/pidscan", {"header": "7E0", "range": "221100"})[1].get("error"),
                         "a scan is already running")
        scan = None
        for _ in range(80):
            time.sleep(0.1)
            scan = self.call("GET", "/api/state")[1]["scan"]
            if scan and not scan["active"]:
                break
        self.assertFalse(scan["active"])
        self.assertEqual([h["cmd"] for h in scan["hits"]], ["22114F"])  # the sim's soot_calc DID
        self.assertIsNone(scan["error"])
        # cancel path on a bigger scan
        self.call("POST", "/api/pidscan", {"header": "7E0", "range": "221100-2211FF"})
        time.sleep(0.5)
        self.assertEqual(self.call("POST", "/api/pidscan", {"cancel": True})[1], {"cancelled": True})
        scan = {}
        for _ in range(40):  # the cancel publishes on the next draw tick
            time.sleep(0.1)
            scan = self.call("GET", "/api/state")[1]["scan"] or {}
            if scan.get("error"):
                break
        self.assertEqual((scan["active"], scan["error"]), (False, "cancelled"))
        self.assertLess(scan["done"], scan["total"])
        # validation
        self.assertEqual(self.call("POST", "/api/pidscan", {"header": "7E0", "range": "2E1100-2E11FF"})[0], 400)
        self.assertEqual(self.call("POST", "/api/pidscan", {"header": "7E0", "range": "221000-2212FF"})[0], 400)

    def test_events_stream(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/events", timeout=5) as r:
            line = r.readline().decode()
        self.assertTrue(line.startswith("data: {"))

    def test_adapter_scan_persists_in_state_and_manual_mac(self):
        status, body = self.call("POST", "/api/adapter/scan", {})
        self.assertEqual(status, 200)
        self.assertTrue(body["adapters"])
        state = self.call("GET", "/api/state")[1]
        ascan = state["adapter_scan"]
        self.assertIsNotNone(ascan)
        self.assertFalse(ascan["active"])
        self.assertIsNone(ascan["error"])
        self.assertEqual(ascan["adapters"][0]["name"], "Vgate iCar Pro (sim)")

        status, _ = self.call("POST", "/api/adapter", {"address": "10:21:3E:4F:F6:07", "kind": "", "name": ""})
        self.assertEqual(status, 200)
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["bluetooth"]["mac"], saved["bluetooth"]["kind"]), ("10:21:3E:4F:F6:07", ""))

    def test_logs_endpoint_and_safe_rotating_handler(self):
        ensure_ring()
        marker = "dashpi-test-log-marker-10213E4FF607"
        logging.getLogger("dashpi.test").info(marker)
        status, body = self.call("GET", "/api/logs?lines=100")
        self.assertEqual(status, 200)
        self.assertTrue(any(marker in ln for ln in body["lines"]))

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/logs?download=1", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue(r.headers.get("Content-Type", "").startswith("text/plain"))
            self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
            txt = r.read().decode("utf-8")
        self.assertIn(marker, txt)

        log_path = self.tmp / "dashpi.log"
        fh = SafeRotatingFileHandler(str(log_path), maxBytes=4096, backupCount=1, encoding="utf-8", delay=True)
        try:
            rec = logging.LogRecord("dashpi.test", logging.INFO, __file__, 1, marker, (), None)
            fh.emit(rec)
            fh.flush()
            self.assertIn(marker, log_path.read_text(encoding="utf-8"))
            fh.stream.close()
            fh.stream = None

            def boom(*_a, **_kw):
                raise OSError("read-only filesystem")

            fh._open = boom
            fh.emit(rec)  # must not raise
        finally:
            fh.close()

    def test_diagnostics_endpoint_and_write_diagnostics(self):
        ensure_ring()
        t0 = time.monotonic()
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/diagnostics", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertTrue(r.headers.get("Content-Type", "").startswith("text/plain"))
            body = r.read().decode("utf-8")
        self.assertLess(time.monotonic() - t0, 5.0)
        for hdr in ("=== SUMMARY ===", "=== CONFIG & STATE ===", "=== DASHPI MEMORY RING (DEBUG+) ==="):
            self.assertIn(hdr, body)

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/diagnostics?download=1", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertIn('filename="dashpi-diagnostics.txt"', r.headers.get("Content-Disposition", ""))

        diag_out = self.tmp / "dashpi-diag.txt"
        self.assertTrue(write_diagnostics(str(diag_out), body))
        self.assertEqual(diag_out.read_text(encoding="utf-8"), body)
        self.assertFalse(write_diagnostics(str(self.tmp / "missing" / "dashpi-diag.txt"), body))


class RegenStatsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        from dashpi.regenstats import RegenStats
        self.cls = RegenStats
        self.path = str(Path(self.dir) / "dashpi-stats.json")

    def test_regen_cycle_counted_and_km_reset(self):
        s = self.cls(self.path)
        # drive 10 s at 36 km/h -> 0.1 km
        for i in range(10):
            s.update(float(i), 1000.0 + i, False, 36.0)
        self.assertAlmostEqual(s.sensor_values()["stat_km_since"], 0.1, places=1)
        # regen from t=10 to t=610 (10 minutes)
        for i in range(10, 611, 10):
            s.update(float(i), 1000.0 + i, True, 30.0)
        self.assertNotIn("stat_count", s.sensor_values())  # still running: nothing finished
        s.update(620.0, 1620.0, False, 30.0)  # regen ends
        v = s.sensor_values()
        self.assertEqual(v["stat_count"], 1.0)
        self.assertAlmostEqual(v["stat_last_min"], 610 / 60, places=1)
        self.assertEqual(v["stat_km_since"], 0.0)  # reset at the end of the regen
        self.assertIn("stat_h_since", v)

    def test_short_blip_not_a_regen(self):
        s = self.cls(self.path)
        s.update(0.0, 1000.0, True, 0.0)
        s.update(10.0, 1010.0, False, 0.0)  # 10 s: noise, not a regen
        self.assertNotIn("stat_count", s.sensor_values())

    def test_persistence_roundtrip(self):
        s = self.cls(self.path)
        for i in range(0, 310, 10):
            s.update(float(i), 1000.0 + i, True, 0.0)
        s.update(320.0, 1320.0, False, 0.0)
        again = self.cls(self.path)
        v = again.sensor_values()
        self.assertEqual(v["stat_count"], 1.0)
        self.assertAlmostEqual(v["stat_avg_min"], 320 / 60, places=1)

    def test_start_soot_averaged_and_persisted(self):
        wall = 1000.0
        s = self.cls(self.path)
        for start_g, base in ((16.0, 0), (18.0, 1000)):
            for i in range(0, 310, 10):
                s.update(float(base + i), wall + base + i, True, 50.0, start_g - i * 0.01)
            s.update(float(base + 320), wall + base + 320, False, 50.0, 4.0)
        self.assertAlmostEqual(s.sensor_values()["stat_start_g"], 17.0, places=1)
        again = self.cls(self.path)
        self.assertAlmostEqual(again.sensor_values()["stat_start_g"], 17.0, places=1)

    def test_no_soot_no_sensor(self):
        s = self.cls(self.path)
        for i in range(0, 310, 10):
            s.update(float(i), 1000.0 + i, True, 50.0)  # no soot fed
        s.update(320.0, 1320.0, False, 50.0)
        self.assertNotIn("stat_start_g", s.sensor_values())

    def test_corrupt_file_starts_clean(self):
        Path(self.path).write_text("not json")
        s = self.cls(self.path)
        self.assertEqual(s.data["count"], 0)


class VirtualSensor(unittest.TestCase):
    def test_empty_cmd_validates_and_other_checks_apply(self):
        c = cfg()
        virt = [p for p in c["pids"] if p["cmd"] == ""]
        self.assertTrue(len(virt) >= 5)
        for p in virt:
            self.assertIn("stat_", p["name"])

    def test_virtual_never_queried(self):
        poller = Poller(NS(query=lambda h, c: None), cfg()["pids"], "7E0")
        virt = next(p for p in poller.pids if not p["cmd"])
        real = next(p for p in poller.pids if p["cmd"] == "010C")
        poller.tick(1.0)
        self.assertLessEqual(virt["name"] not in poller.values, True)
        self.assertIn(real["name"], poller.next_due)

    def test_stats_screen_valid(self):
        c = cfg()
        stats = c["screens"][-1]
        self.assertEqual(stats["type"], "tiles")
        for slot in (*stats["main"], *stats["bottom"]):
            self.assertTrue(slot["pid"].startswith("stat_"))


class ConfigFallback(unittest.TestCase):
    """FAT32 power cuts truncate dashpi.json; load must fall back, never raise."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "dashpi.json"

    def test_zero_byte_falls_back_to_bak(self):
        good = json.loads(CONFIG.read_text())
        bak = self.tmp / "dashpi.json.bak"
        bak.write_text(json.dumps(good))
        self.path.write_bytes(b"")  # truncated by a power cut
        c = load_config(str(self.path))
        self.assertEqual(c["display"]["language"], good["display"]["language"])

    def test_log_file_retains_a_long_test(self):
        from dashpi import logs

        logs.setup(str(self.tmp / "dashpi.log"))
        fh = logs._file_handler
        self.assertIsNotNone(fh)
        self.assertEqual((fh.maxBytes, fh.backupCount), (1024 * 1024, 3))

    def test_both_broken_boot_package_defaults(self):
        self.path.write_bytes(b"")
        (self.tmp / "dashpi.json.bak").write_text("{nope")
        c = load_config(str(self.path))  # must not raise
        self.assertEqual(c["bluetooth"]["mac"], "")  # package defaults ship no adapter


class LanguageTests(unittest.TestCase):
    def test_default_language_is_english(self):
        c = cfg()
        self.assertEqual(c["display"]["language"], "en")
        del c["display"]["language"]
        validate(c)
        self.assertEqual(c["display"]["language"], "en")

    def test_sensor_i18n_tables_complete_and_bounded(self):
        c = cfg()
        for p in c["pids"]:
            self.assertIn(p["name"], SENSOR_I18N)
        for name, entry in SENSOR_I18N.items():
            for lang in ("en", "cs"):
                self.assertIn(lang, entry["labels"], name)
                self.assertIn(lang, entry["titles"], name)
                self.assertTrue(1 <= len(entry["labels"][lang]) <= 10, (name, lang, entry["labels"][lang]))
                self.assertTrue(1 <= len(entry["titles"][lang]) <= 24, (name, lang, entry["titles"][lang]))
        for entry in LIBRARY:
            self.assertEqual(entry["label"], entry["labels"]["en"])

    def test_sensor_label_and_title_preserve_custom_overrides(self):
        soot = {"name": "soot_calc", "label": "Soot", "title": "DPF SOOT LOAD"}
        self.assertEqual(sensor_label(soot, "cs"), "Saze")
        self.assertEqual(sensor_title(soot, "cs"), "ZAPLNĚNÍ DPF")

        legacy_soot = {"name": "soot_calc", "label": "Soot", "title": "ZAPLNĚNÍ DPF"}
        legacy_count = {"name": "stat_count", "label": "POČET", "title": "POČET REGENERACÍ"}
        legacy_km = {"name": "stat_km_since", "label": "KM OD REG", "title": "KM OD REGENERACE"}
        self.assertEqual(sensor_title(legacy_soot, "en"), "DPF SOOT LOAD")
        self.assertEqual((sensor_label(legacy_count, "en"), sensor_label(legacy_km, "en")), ("Count", "km regen"))
        self.assertEqual((sensor_label(legacy_count, "cs"), sensor_label(legacy_km, "cs")), ("Počet", "km od reg"))

        empty = {"name": "soot_calc", "label": "", "title": ""}
        self.assertEqual((sensor_label(empty, "en"), sensor_title(empty, "en")), ("Soot", "DPF SOOT LOAD"))
        self.assertEqual((sensor_label(empty, "cs"), sensor_title(empty, "cs")), ("Saze", "ZAPLNĚNÍ DPF"))

        custom = {"name": "soot_calc", "label": "My Soot", "title": "MY CUSTOM DPF"}
        self.assertEqual((sensor_label(custom, "cs"), sensor_title(custom, "cs")), ("My Soot", "MY CUSTOM DPF"))
        self.assertEqual(title_of({"type": "focus", "title": "Custom Screen"}, soot, "cs"), "CUSTOM SCREEN")

        unknown = {"name": "custom_1", "label": "Boost", "title": "TURBO BOOST"}
        self.assertEqual((sensor_label(unknown, "cs"), sensor_title(unknown, "cs")), ("Boost", "TURBO BOOST"))

    def test_render_differs_across_languages_landscape_and_portrait(self):
        c = cfg()
        values = {"soot_calc": 14.2, "dpf_temp": 612, "battery": 13.9, "coolant": 88, "rpm": 1900,
                  "stat_km_since": 120, "stat_h_since": 2.1, "stat_last_min": 11.0,
                  "stat_avg_min": 12.0, "stat_count": 4, "stat_start_g": 17.0}
        for size in ((250, 122), (122, 250)):
            for screen, status in ((0, "LIVE"), (0, "NO LINK"), (2, "LIVE")):
                frames = {}
                for lang in ("en", "cs"):
                    c["display"]["language"] = lang
                    frames[lang] = render({"status": status, "values": values, "last": values}, c, size, screen).tobytes()
                self.assertNotEqual(frames["en"], frames["cs"], (size, screen, status))

    def test_html_i18n_parity_and_notes(self):
        html = (Path(__file__).resolve().parent.parent / "dashpi" / "static" / "index.html").read_text(encoding="utf-8")
        m_i18n = re.search(r"const I18N = (\{.*?\});\n\nconst SENSOR_NOTES_CS = (\{.*?\});", html, re.S)
        self.assertIsNotNone(m_i18n, "could not locate I18N and SENSOR_NOTES_CS blocks")
        i18n = json.loads(m_i18n.group(1))
        notes_cs = json.loads(m_i18n.group(2))

        self.assertEqual(set(i18n), {"en", "cs"})
        self.assertEqual(set(i18n["en"]), set(i18n["cs"]))
        for lang in ("en", "cs"):
            for key, val in i18n[lang].items():
                self.assertTrue(isinstance(val, str) and val.strip(), (lang, key))

        attr_keys = re.findall(r'data-i18n(?:-(?:placeholder|alt))?="([^"]+)"', html)
        self.assertTrue(attr_keys)
        for key in attr_keys:
            self.assertIn(key, i18n["en"], key)
            self.assertIn(key, i18n["cs"], key)

        for p in cfg()["pids"]:
            if p.get("note"):
                self.assertTrue(notes_cs.get(p["name"]), p["name"])


class InvertModeTests(unittest.TestCase):
    def test_validation_default_and_types(self):
        c = cfg()
        self.assertIs(c["display"]["invert"], False)
        del c["display"]["invert"]
        validate(c)
        self.assertIs(c["display"]["invert"], False)
        for val in (True, False):
            c["display"]["invert"] = val
            validate(c)
        for bad in ("dark", 1, 0, None):
            c = cfg()
            c["display"]["invert"] = bad
            with self.assertRaises(ValueError):
                validate(c)

    def test_render_invert_exact_complement_all_screens_and_offline(self):
        c_white = cfg()
        c_dark = cfg()
        c_dark["display"]["invert"] = True
        values = {"soot_calc": 19.2, "dpf_temp": 612, "coolant": 92, "rpm": 2150, "battery": 11.6,
                  "stat_km_since": 120, "stat_h_since": 2.1, "stat_last_min": 11.0,
                  "stat_avg_min": 12.0, "stat_count": 4, "stat_start_g": 17.0}
        for size in ((250, 122), (122, 250)):
            for screen, status in ((0, "LIVE"), (1, "LIVE"), (2, "LIVE"), (0, "NO LINK")):
                snap = {"status": status, "values": values, "last": values}
                white = render(snap, c_white, size, screen)
                dark = render(snap, c_dark, size, screen)
                self.assertEqual((dark.size, dark.mode), (size, "1"))
                self.assertEqual(dark.tobytes(), ImageChops.invert(white).tobytes(), (size, screen, status))

    def test_apply_invert_triggers_full_refresh(self):
        from dashpi.app import App

        class SpyDisplay:
            size = (250, 122)
            rotate = 0

            def __init__(self):
                self.calls = []

            def show(self, img, full=False):
                self.calls.append(full)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            c = cfg()
            p.write_text(json.dumps(c))
            spy = SpyDisplay()
            app = App(c, str(p), sim=True, sim_at=100, display=spy, web=False)
            app.source.drop_every = 0
            try:
                app.source.connect()
                app.link_up = True
                app.poller.values["soot_calc"] = (10.0, 1.0)
                app._draw(1.0)
                app.poller.values["soot_calc"] = (11.0, 2.0)
                app._draw(2.0)
                self.assertEqual(spy.calls, [True, False])

                c2 = copy.deepcopy(c)
                c2["display"]["invert"] = True
                app._apply(c2)
                app._draw(3.0)
                self.assertEqual(spy.calls, [True, False, True])
            finally:
                app.source.close()

    def test_offline_centered_without_last_and_in_portrait(self):
        c = cfg()
        for lang in ("en", "cs"):
            c["display"]["language"] = lang
            snap = {"status": "NO LINK", "values": {}, "last": {}}
            for size, tol_x, tol_y in (((250, 122), 10, 8), ((122, 250), 8, 10)):
                img = render(snap, c, size, 0)
                bbox = ImageChops.invert(img).getbbox()
                self.assertIsNotNone(bbox)
                x0, y0, x1, y1 = bbox
                self.assertGreater(x0, 0)
                self.assertGreater(y0, 0)
                self.assertLess(x1, size[0])
                self.assertLess(y1, size[1])
                self.assertLessEqual(abs((x0 + x1) / 2 - size[0] / 2), tol_x, (lang, size, bbox))
                self.assertLessEqual(abs((y0 + y1) / 2 - size[1] / 2), tol_y, (lang, size, bbox))

        # With last values in portrait and landscape, renders without clipping.
        vals = {"soot_calc": 12.84, "dpf_temp": 236}
        for size in ((250, 122), (122, 250)):
            img = render({"status": "ECU OFF", "values": {}, "last": vals}, c, size, 0)
            self.assertEqual((img.size, img.mode), (size, "1"))


class OptimizationTests(unittest.TestCase):
    def test_mode22_and_mode09_skip_single_reply_suffix(self):
        class EchoLink(FakeLink):
            def transact(self, cmd, timeout):
                self.sent.append(cmd)
                if cmd == "ATZ":
                    return "\r\rELM327 v2.3\r>"
                if cmd.startswith("AT"):
                    return "OK\r>"
                if cmd == "010C1":
                    return "410C1AF8\r>"
                if cmd == "22114F":
                    return "62114F0420\r>"
                if cmd == "0902":
                    return "49020154\r>"
                return "?\r>"

        link = EchoLink()
        elm = Elm327(lambda: link)
        elm.connect()
        self.assertEqual(elm.query("7E0", "010C"), bytes([0x1A, 0xF8]))
        self.assertEqual(elm.query("7E0", "22114F"), bytes([0x04, 0x20]))
        self.assertEqual(elm.query("7E0", "0902"), bytes([0x01, 0x54]))
        self.assertIn("010C1", link.sent)
        self.assertNotIn("22114F1", link.sent)
        self.assertNotIn("09021", link.sent)

    def test_open_link_classic_tries_rfcomm_before_pair_and_caches(self):
        from dashpi import bt

        bt._paired_ok.clear()
        calls = []

        class OkRfcomm:
            kind = "classic"
            channel = 1

            def __init__(self, addr, ch):
                self.addr = addr

            def open(self):
                calls.append("open")

        with patch.object(bt, "RfcommLink", OkRfcomm), patch.object(
            bt, "pair", side_effect=AssertionError("pair must not be called when RFCOMM connects directly")
        ):
            link = bt.open_link("10:21:3E:4F:F6:07", "classic")
            self.assertIsInstance(link, OkRfcomm)
            self.assertIn("10:21:3E:4F:F6:07", bt._paired_ok)
            self.assertEqual(calls, ["open"])

        # Subsequent reconnect after transient fail skips pair() because address is cached in _paired_ok
        class FailRfcomm:
            kind = "classic"

            def __init__(self, addr, ch):
                pass

            def open(self):
                calls.append("fail_open")
                raise LinkError("Host is down")

        with patch.object(bt, "RfcommLink", FailRfcomm), patch.object(bt, "_has_dbus", return_value=True), patch.object(
            bt, "pair", side_effect=AssertionError("cached paired MAC must skip pair()")
        ):
            with self.assertRaises(LinkError):
                bt.open_link("10:21:3E:4F:F6:07", "classic")

        # Uncached MAC falls back to pair() once and retries RFCOMM
        bt._paired_ok.clear()
        attempts = [0]

        class PairThenOkRfcomm:
            kind = "classic"

            def __init__(self, addr, ch):
                pass

            def open(self):
                attempts[0] += 1
                calls.append(f"open#{attempts[0]}")
                if attempts[0] == 1:
                    raise LinkError("not paired")

        with patch.object(bt, "RfcommLink", PairThenOkRfcomm), patch.object(bt, "_has_dbus", return_value=True), patch.object(
            bt, "pair", side_effect=lambda addr: calls.append(f"pair:{addr}")
        ):
            bt.open_link("AA:BB:CC:DD:EE:FF", "classic")
            self.assertEqual(calls[-3:], ["open#1", "pair:AA:BB:CC:DD:EE:FF", "open#2"])

    def test_epd_display_skips_clear_and_double_init_and_fast_driver(self):
        from dashpi.display import EpdDisplay, _FastEpd2in13V4

        ops = []

        class SpyEpd:
            width, height = 122, 250

            def init(self):
                ops.append("init")

            def Clear(self, _color=0xFF):
                ops.append("Clear")

            def getbuffer(self, img):
                return bytearray(img.tobytes("raw"))

            def displayPartBaseImage(self, _buf):
                ops.append("base")

            def displayPartial(self, _buf):
                ops.append("part")

            def sleep(self):
                ops.append("sleep")

        pkg = NS(__path__=[])
        mod = NS(EPD=SpyEpd)
        with patch.dict(sys.modules, {"waveshare_epd": pkg, "waveshare_epd.epd2in13_V4": mod}):
            disp = EpdDisplay("epd2in13_V4", full_every=3)
            img = Image.new("1", (250, 122), 255)
            disp.show(img)
            disp.show(img)
            disp.show(img)
            disp.show(img)  # count==3 triggers full refresh -> must re-init now
            self.assertNotIn("Clear", ops)
            self.assertEqual(ops, ["init", "base", "part", "part", "init", "base"])

        # _FastEpd2in13V4 with mocked spidev and lgpio
        gpio_writes = []
        spi_calls = []

        class FakeSpi:
            def open(self, bus, dev):
                spi_calls.append(("open", bus, dev))

            def writebytes(self, data):
                spi_calls.append(("cmd_or_data", list(data)))

            def writebytes2(self, data):
                spi_calls.append(("bulk", len(data)))

            def close(self):
                spi_calls.append(("close",))

        fake_lgpio = NS(
            SET_PULL_NONE=0,
            gpiochip_open=lambda idx: 7,
            gpiochip_close=lambda h: gpio_writes.append(("chip_close", h)),
            gpio_claim_output=lambda h, pin, lvl: gpio_writes.append(("out", pin, lvl)),
            gpio_claim_input=lambda h, pin, flags=0: gpio_writes.append(("in", pin)),
            gpio_write=lambda h, pin, val: gpio_writes.append(("w", pin, val)),
            gpio_read=lambda h, pin: 0,
        )
        fake_spidev = NS(SpiDev=FakeSpi)
        fast = _FastEpd2in13V4(fake_spidev, fake_lgpio)
        fast.init()
        buf = fast.getbuffer(Image.new("1", (250, 122), 255))
        self.assertEqual(len(buf), (128 // 8) * 250)
        fast.displayPartBaseImage(buf)
        fast.displayPartial(buf)
        fast.sleep()
        self.assertIn(("open", 0, 0), spi_calls)
        self.assertIn(("bulk", len(buf)), spi_calls)
        self.assertIn(("close",), spi_calls)
        self.assertIn(("chip_close", 7), gpio_writes)

    def test_fit_binary_search_matches_linear(self):
        from dashpi.render import fit, font

        d = ImageDraw.Draw(Image.new("1", (250, 250), 255))

        def linear_fit(text, max_w, max_h, start, mono):
            for size in range(max(6, int(start)), 5, -1):
                f = font(size, mono)
                left, top, right, _ = d.textbbox((0, 0), text, font=f, anchor="ls")
                if right - left <= max_w and -top <= max_h:
                    return size
            return 6

        for mono in (False, True):
            for s in ("15.24", "DPF SOOT LOAD", "PROBÍHÁ REGENERACE", "100%", "--"):
                for mw, mh, st in ((40, 20, 48), (180, 60, 90), (80, 15, 30), (15, 10, 20)):
                    self.assertEqual(fit(d, s, mw, mh, st, mono).size, linear_fit(s, mw, mh, st, mono), (s, mw, mh, mono))

    def test_poller_focus_first_ecu_offline_bail_and_error_reason(self):
        c = cfg()
        c["pids"] = [
            {"name": "bg_cool", "cmd": "0105", "interval_s": 5, "offset": -40},
            {"name": "soot_calc", "cmd": "22114F", "interval_s": 3, "length": 2, "scale": 0.01},
            {"name": "battery", "cmd": "ATRV", "interval_s": 5},
        ]
        asked = []

        class ScriptedSource:
            last_raw = "NO DATA"

            def query(self, _header, cmd):
                asked.append(cmd)
                if cmd == "0100":
                    return bytes([0x88, 0x00, 0x00, 0x00])  # supports PID 01 (0101) and PID 05 (0105)
                if cmd == "22114F":
                    self.last_raw = "7F2231"
                    return None
                if cmd == "0105":
                    return bytes([130])
                if cmd == "ATRV":
                    return "12.8V\r>"
                return None

        poller = Poller(ScriptedSource(), c["pids"], "7E0")
        poller.focus = {"soot_calc", "battery"}
        poller.all_fast = True
        poller.tick(1.0)
        self.assertEqual(asked, ["0100", "22114F", "ATRV", "0105"])
        self.assertEqual(poller.errors["soot_calc"], "7F2231")

        # EcuOffline skips remaining non-AT OBD PIDs in the same tick while keeping ATRV
        asked.clear()

        class OfflineSource:
            last_raw = "CAN ERROR"

            def query(self, _header, cmd):
                asked.append(cmd)
                if cmd == "ATRV":
                    return "12.4V\r>"
                raise EcuOffline("CAN ERROR")

        p2 = Poller(OfflineSource(), c["pids"], "7E0")
        p2.focus = {"soot_calc", "battery"}
        p2.tick(1.0)
        self.assertEqual(asked, ["0100", "ATRV"])
        self.assertIs(p2.ecu_ok, False)
        self.assertAlmostEqual(p2.values["battery"][0], 12.4)

    def test_shared_lazy_png_and_nodata_error(self):
        from dashpi.web import Shared

        with tempfile.TemporaryDirectory() as tmp:
            c = cfg()
            s = Shared(c, str(Path(tmp) / "c.json"), sim=True)
            img1 = Image.new("1", (250, 122), 255)
            snap = {
                "status": "LIVE",
                "values": {p["name"]: None for p in c["pids"]},
                "last": {},
                "health": {p["name"]: ("nodata" if p["name"] == "soot_calc" else "waiting") for p in c["pids"]},
                "errors": {"soot_calc": "NO DATA"},
                "supported": [],
            }
            s.publish(snap, img1, c, 0, False, {"connected": True})
            self.assertEqual(s.version, 1)
            self.assertEqual(s.frame, b"")  # lazy: not encoded during publish()
            st = json.loads(s.state_json)
            soot_item = next(it for it in st["items"] if it["name"] == "soot_calc")
            self.assertEqual(soot_item["error"], "NO DATA")

            # Identical frame does not bump version
            s.publish(snap, img1.copy(), c, 0, False, {"connected": True})
            self.assertEqual(s.version, 1)

            png = s.frame_png()
            self.assertTrue(png.startswith(b"\x89PNG"))
            self.assertEqual(s.frame, png)


class CandidateProbe(unittest.TestCase):
    """DPF-style sensors carry candidate DIDs; the poller binds the first plausible answer."""

    def soot(self):
        return next(p for p in cfg()["pids"] if p["name"] == "soot_calc")

    def test_binds_extended_session_candidate_after_nrcs(self):
        calls = []

        class Src:
            last_raw = "7F2231"

            def query(self, _header, cmd, session=None):
                calls.append((cmd, session))
                if cmd == "0100":
                    return bytes([0x80, 0x00, 0x00, 0x00])
                if cmd == "22114F" and session == "ext":
                    return (1850).to_bytes(2, "big")  # 18.50 g
                return None

        poller = Poller(Src(), [self.soot()], "7E0")
        poller.focus = {"soot_calc"}
        poller.tick(1.0)
        self.assertEqual(poller.bound["soot_calc"]["cmd"], "22114F")
        self.assertAlmostEqual(poller.values["soot_calc"][0], 18.5)
        self.assertIn(("22114F", "ext"), calls)
        poller.tick(10.0)  # due again, but probing happens once per connection
        self.assertEqual([c for c, _ in calls].count("222609"), 1)

    def test_implausible_value_is_skipped(self):
        class Src:
            last_raw = ""

            def query(self, _header, cmd, session=None):
                if cmd == "0100":
                    return bytes([0x80, 0x00, 0x00, 0x00])
                if cmd == "222609":
                    return b"\xff\xff"  # signed -1 -> -0.01 g: outside [0, 80]
                if cmd == "22208B":
                    return (2000).to_bytes(2, "big")  # 20.0 g
                return None

        poller = Poller(Src(), [self.soot()], "7E0")
        poller.tick(1.0)
        self.assertEqual(poller.bound["soot_calc"]["cmd"], "22208B")
        self.assertAlmostEqual(poller.values["soot_calc"][0], 20.0)

    def test_all_candidates_fail_means_unsupported_and_no_reprobe(self):
        calls = []

        class Src:
            last_raw = "7F2231"

            def query(self, _header, cmd, session=None):
                calls.append(cmd)
                return bytes([0x80, 0x00, 0x00, 0x00]) if cmd == "0100" else None

        soot = self.soot()
        poller = Poller(Src(), [soot], "7E0")
        poller.focus = {"soot_calc"}
        poller.tick(1.0)
        poller.tick(10.0)
        self.assertEqual(poller.status_of(soot, 10.0), "unsupported")
        self.assertEqual(calls.count("222609"), 1)

    def test_not_answering_warning_deduped_across_reconfigure(self):
        pids = [{"name": "soot_calc", "cmd": "22114F", "interval_s": 3, "length": 2, "scale": 0.01}]

        class Src:
            last_raw = "7F2231"

            def query(self, _header, cmd):
                return bytes([0x80, 0x00, 0x00, 0x00]) if cmd == "0100" else None

        poller = Poller(Src(), pids, "7E0")
        poller.focus = {"soot_calc"}
        with self.assertLogs("dashpi.poller", level="WARNING") as cm:
            for t in (1.0, 4.0, 7.0):
                poller.tick(t)
            poller.reconfigure(pids)  # phone save used to reset misses and re-warn
            for t in (8.0, 11.0, 14.0):
                poller.tick(t)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("not answering (7F2231)", cm.output[0])

    def test_validate_candidates(self):
        from dashpi.config import validate_pid

        good = validate_pid({"name": "soot_calc", "cmd": "22114F",
                             "candidates": [{"cmd": "222609", "signed": True, "range": [0, 80]},
                                            {"cmd": "22114f", "session": "ext", "range": [0, 80]}]})
        self.assertEqual(good["candidates"][1]["cmd"], "22114F")
        with self.assertRaises(ValueError):
            validate_pid({"name": "soot_calc", "cmd": "22114F", "candidates": [{"cmd": "999999"}]})
        with self.assertRaises(ValueError):
            validate_pid({"name": "soot_calc", "cmd": "22114F", "candidates": [{"cmd": "222609", "session": "weird"}]})
        with self.assertRaises(ValueError):
            validate_pid({"name": "soot_calc", "cmd": "22114F", "range": [80, 0]})


class Enhancements(unittest.TestCase):
    def test_debounce_regen_holds_flips(self):
        from dashpi.render import debounce_regen

        self.assertFalse(debounce_regen(True, False, 5.0, 0.0))  # start needs 10s stable
        self.assertTrue(debounce_regen(True, False, 11.0, 0.0))
        self.assertTrue(debounce_regen(False, True, 30.0, 11.0))  # finish needs 60s stable
        self.assertFalse(debounce_regen(False, True, 72.0, 11.0))
        self.assertTrue(debounce_regen(True, True, 100.0, 0.0))  # no flip pending

    def test_offline_marker_warning_throttled(self):
        from dashpi import elm327
        from dashpi.elm327 import EcuOffline, parse_response

        elm327._last_offline_warn = 0.0
        with self.assertLogs("dashpi.elm327", level="WARNING") as cm:
            for _ in range(3):
                with self.assertRaises(EcuOffline):
                    parse_response("010C", "CAN ERROR\r>")
        self.assertEqual(len(cm.records), 1)

    def test_snapshot_reports_bound_cmd(self):
        class Src:
            last_raw = ""

            def query(self, _header, cmd, session=None):
                if cmd == "0100":
                    return bytes([0x80, 0x00, 0x00, 0x00])
                if cmd == "222609":
                    return (1234).to_bytes(2, "big")
                return None

        soot = next(p for p in cfg()["pids"] if p["name"] == "soot_calc")
        poller = Poller(Src(), [soot], "7E0")
        poller.tick(1.0)
        self.assertEqual(poller.snapshot(1.0, True, False)["bound"], {"soot_calc": "222609"})

    def test_apply_engine_profile_persists(self):
        from dashpi.web import Shared

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "c.json")
            s = Shared(cfg(), path, sim=True)
            s.apply_profile("vag-ea189")
            saved = json.loads(Path(path).read_text())
            soot = next(p for p in saved["pids"] if p["name"] == "soot_calc")
            self.assertEqual(soot["candidates"][0]["cmd"], "22114F")
            self.assertEqual(soot["candidates"][0]["session"], "ext")
            self.assertEqual(saved["engine_profile"], "vag-ea189")
            s.apply_profile("generic")
            saved = json.loads(Path(path).read_text())
            soot = next(p for p in saved["pids"] if p["name"] == "soot_calc")
            self.assertNotIn("candidates", soot)
            with self.assertRaises(ValueError):
                s.apply_profile("nope")

    def test_preserve_config_merge(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("preserve_config", Path(__file__).parent.parent / "tools" / "preserve_config.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        seed = cfg()
        old = copy.deepcopy(seed)
        old["display"]["language"] = "cs"
        old["display"]["rotate"] = 90
        soot = next(p for p in old["pids"] if p["name"] == "soot_calc")
        soot["candidates"] = [{"cmd": "22114F"}]  # stale pre-fix probing list
        soot["enabled"] = True
        old["pids"].append({"name": "my_custom", "cmd": "0105", "offset": -40})
        merged = mod.merge(old, seed)
        self.assertEqual(merged["display"]["language"], "cs")
        self.assertEqual(merged["display"]["rotate"], 90)
        self.assertIn("my_custom", [p["name"] for p in merged["pids"]])
        soot = next(p for p in merged["pids"] if p["name"] == "soot_calc")
        self.assertEqual(soot["candidates"][0]["cmd"], "222609")  # refreshed from seed
        validate(merged)  # raises if the merge produced an invalid config


class ScreenCustomization(unittest.TestCase):
    def test_slots_normalize_and_validate(self):
        c = cfg()
        c["screens"] = [
            {"type": "list", "title": "DPF", "invert": True, "rows": [
                "soot_calc",
                {"pid": "coolant", "decimals": 1, "unit": "°F", "label": "H2O", "bar": False}]},
            {"type": "focus", "pid": {"pid": "rpm", "decimals": 0}, "sub": ["battery"]},
        ]
        validate(c)
        self.assertEqual(c["screens"][0]["rows"][0], {"pid": "soot_calc"})
        self.assertEqual(c["screens"][0]["rows"][1]["unit"], "°F")
        self.assertEqual(c["screens"][1]["pid"], {"pid": "rpm", "decimals": 0})

        def bad(screen):
            cc = cfg()
            cc["screens"] = [screen]
            with self.assertRaises(ValueError):
                validate(cc)

        bad({"type": "list", "rows": [{"pid": "ghost"}]})
        bad({"type": "list", "rows": [{"pid": "coolant", "decimals": 9}]})
        bad({"type": "list", "rows": [{"pid": "coolant", "bar": "yes"}]})
        bad({"type": "list", "rows": []})
        bad({"type": "list", "invert": "yes", "rows": ["coolant"]})
        bad({"type": "bogus", "rows": ["coolant"]})

    def test_screen_names_handles_objects(self):
        from dashpi.app import screen_names

        self.assertEqual(screen_names({"type": "list", "rows": ["a", {"pid": "b"}]}), {"a", "b"})
        self.assertEqual(screen_names({"type": "focus", "pid": {"pid": "a"}, "sub": ["b"]}), {"a", "b"})
        self.assertEqual(screen_names({"type": "tiles", "main": [{"pid": "a"}], "bottom": [], "top_right": {"pid": "b"}}), {"a", "b"})

    def test_list_layout_and_slot_overrides_render(self):
        c = cfg()
        c["screens"] = [{"type": "list", "title": "DPF", "rows": [
            "soot_calc", {"pid": "coolant", "decimals": 1, "unit": "°F", "label": "H2O"},
            "dpf_temp", "battery", "rpm"]}]
        validate(c)
        snap = {"status": "LIVE", "values": {"soot_calc": 12.3, "coolant": 91.4, "dpf_temp": 480, "battery": 14.1, "rpm": 2100}, "last": {}}
        for size in ((250, 122), (122, 250)):
            img = render(snap, c, size, 0, regen=False)
            self.assertEqual(img.size, size)
            self.assertEqual(img.getextrema(), (0, 255))  # something actually drawn

    def test_per_screen_invert_flips_pixels(self):
        c = cfg()
        values = {"soot_calc": 10.0}
        snap = {"status": "LIVE", "values": values, "last": {}}
        c["screens"] = [{"type": "focus", "pid": "soot_calc", "sub": []}]
        plain = render(snap, c, (250, 122), 0, regen=False)
        c["screens"][0]["invert"] = True
        inv = render(snap, c, (250, 122), 0, regen=False)
        self.assertEqual(plain.tobytes(), ImageChops.invert(inv).tobytes())

    def test_slot_unit_override_skips_conversion(self):
        from dashpi.render import _eff, fmt

        coolant = next(p for p in cfg()["pids"] if p["name"] == "coolant")
        eff = _eff(coolant, {"pid": "coolant", "unit": "°F", "decimals": 1})
        self.assertEqual(fmt(eff, 91.44, {"temperature": "C"}), ("91.4", "°F"))
        self.assertEqual(fmt(coolant, 91.44, {"temperature": "F"}), ("197", "°F"))  # global conversion still works

    def test_out_of_range_value_treated_as_miss(self):
        soot = next(p for p in cfg()["pids"] if p["name"] == "soot_calc")
        calls = {"n": 0}

        class Src:
            last_raw = ""

            def query(self, _header, cmd, session=None):
                if cmd == "0100":
                    return bytes([0x80, 0x00, 0x00, 0x00])
                calls["n"] += 1
                return (1850).to_bytes(2, "big") if calls["n"] <= 2 else b"\xff\xff"  # 655.35 g garbage

        poller = Poller(Src(), [soot], "7E0")
        poller.focus = {"soot_calc"}
        poller.tick(1.0)  # probe binds 222609 at 18.5 g
        self.assertAlmostEqual(poller.values["soot_calc"][0], 18.5)
        before = poller.values["soot_calc"]
        poller.tick(10.0)  # due again: garbage payload must not overwrite the good value
        self.assertEqual(poller.values["soot_calc"], before)
        self.assertEqual(poller.misses["soot_calc"], 1)


if __name__ == "__main__":
    unittest.main()
