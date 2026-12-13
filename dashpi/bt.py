"""Bluetooth: adapter discovery, PIN pairing, and two byte links to an ELM327.

- RfcommLink: Bluetooth Classic SPP (most ELM327 clones, Vgate iCar Pro "BT 3.0"), stdlib socket.
- BleLink: Bluetooth Low Energy (Vgate iCar Pro "BT 4.0", vLinker, many iOS-ready adapters), bleak.
  The UART characteristics are found automatically, so no per-brand UUIDs need configuring.

Discovery and pairing talk to BlueZ over D-Bus through dbus-fast (installed with bleak). Both are
optional: without them, a Classic adapter with a configured MAC still works.
"""

import asyncio
import concurrent.futures
import errno
import importlib.metadata
import logging
import re
import socket
import threading
import time
from dataclasses import asdict, dataclass

log = logging.getLogger(__name__)

OBD_NAME = re.compile(
    r"obd|elm|vgate|icar|v-?link|vlinker|viecar|konnwei|veepeak|vpeak|"
    r"obdlink|carista|kiwi|bafx|bluedriver|ancel|thinkdiag|mucar|topdon|nexas|lelink",
    re.I,
)
SPP_UUID = "00001101-0000-1000-8000-00805f9b34fb"
_STD_GATT = ("00001800-", "00001801-", "0000180a-", "0000180f-")  # GAP, GATT, device info, battery
# Known ELM327-over-BLE UART services, best first. Anything else with notify + write is tried after.
BLE_UART_SERVICES = (
    "0000fff0-0000-1000-8000-00805f9b34fb",  # Vgate iCar Pro BLE and most clones
    "e7810a71-73ae-499d-8c15-faa9aef0c3f2",  # vLinker, OBDLink CX
    "0000ffe0-0000-1000-8000-00805f9b34fb",  # HM-10 style modules
    "000018f0-0000-1000-8000-00805f9b34fb",
)
AGENT_PATH = "/dev/dashpi/agent"
PINS = ("1234", "0000", "6789", "1111")


class LinkError(Exception):
    """Bluetooth or adapter transport failed. Caller should close and reconnect."""


@dataclass
class Candidate:
    name: str
    address: str
    kind: str  # "classic" | "ble"
    rssi: int | None = None
    paired: bool = False
    named_obd: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def rank(cands: list[Candidate]) -> list[Candidate]:
    """Paired first, then names that look like OBD adapters, then strongest signal."""
    return sorted(cands, key=lambda c: (not c.paired, not c.named_obd, -(c.rssi if c.rssi is not None else -200)))


def _has_dbus() -> bool:
    try:
        import dbus_fast  # noqa: F401
    except ImportError:
        return False
    return True


def _has_bleak() -> bool:
    try:
        import bleak  # noqa: F401
        import dbus_fast  # noqa: F401
    except ImportError:
        return False
    return True


def available() -> bool:
    return _has_bleak()


_paired_ok: set[str] = set()


def env_summary() -> str:
    """Short runtime summary for diagnostics logs."""
    af_bt = hasattr(socket, "AF_BLUETOOTH")
    vers = {}
    for pkg in ("bleak", "dbus-fast"):
        try:
            vers[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            vers[pkg] = "missing"
    return f"af_bt={af_bt} bleak={vers['bleak']} dbus_fast={vers['dbus-fast']}"


class _Loop:
    """One asyncio loop in a daemon thread. bleak notifications and D-Bus calls live here."""

    _inst = None
    _lock = threading.Lock()

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="bt-asyncio", daemon=True).start()

    @classmethod
    def get(cls) -> "_Loop":
        with cls._lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    def run(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError as e:
            fut.cancel()
            raise LinkError(f"timed out after {timeout:.0f}s") from e


# ---------------------------------------------------------------- links


class RfcommLink:
    kind = "classic"

    def __init__(self, address: str, channel: int | None = None):
        self.address, self.channel = address, channel
        self._sock: socket.socket | None = None

    @property
    def is_open(self) -> bool:
        return self._sock is not None

    def open(self) -> None:
        self.close()
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise LinkError("this Python was built without Bluetooth sockets (use Raspberry Pi OS's python3)")
        channels = [self.channel] if self.channel else [1, 2, 3]  # SPP is nearly always channel 1
        log.info("RFCOMM %s: connecting (channels=%s)", self.address, channels)
        errors = []
        for ch in channels:
            try:
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            except OSError as e:
                raise LinkError(f"cannot create RFCOMM socket: {e}") from e
            s.settimeout(4)
            try:
                s.connect((self.address, ch))
            except OSError as e:
                s.close()
                log.info("RFCOMM %s ch%d failed: errno=%s (%s)", self.address, ch, e.errno, e.strerror or e)
                errors.append(f"ch{ch}: {e.strerror or e}")
                if not self.channel and ch == 1 and e.errno in (
                    errno.EHOSTDOWN,
                    errno.EHOSTUNREACH,
                    errno.ETIMEDOUT,
                    errno.ENETDOWN,
                ):
                    break
                continue
            self._sock, self.channel = s, ch
            log.info("RFCOMM %s: connected on channel %d", self.address, ch)
            return
        raise LinkError(f"RFCOMM {self.address}: {'; '.join(errors)}")

    def transact(self, cmd: str, timeout: float) -> str:
        s = self._sock
        if not s:
            raise LinkError("not connected")
        try:
            s.setblocking(False)  # drop late bytes from an earlier timed-out reply
            stale = b""
            try:
                while chunk := s.recv(512):
                    stale += chunk
            except (BlockingIOError, InterruptedError):
                pass
            if stale:
                log.debug("RFCOMM %s stale RX dropped: %r", self.address, stale)
            s.settimeout(timeout)
            log.debug("RFCOMM %s TX: %r", self.address, cmd)
            s.sendall(cmd.encode("ascii") + b"\r")
            buf = b""
            while b">" not in buf:
                chunk = s.recv(512)
                if not chunk:
                    log.warning("RFCOMM %s: adapter closed connection during %s", self.address, cmd)
                    raise LinkError("adapter closed the connection")
                buf += chunk
        except OSError as e:  # includes socket timeout
            log.warning("RFCOMM %s error on %s: errno=%s (%s)", self.address, cmd, e.errno, e)
            self.close()
            raise LinkError(f"{cmd}: {e}") from e
        text = buf.decode("ascii", "replace")
        log.debug("RFCOMM %s RX (%s): %r", self.address, cmd, text)
        return text

    def close(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None


def pick_chars(services) -> tuple:
    """(write_char, notify_char, write_with_response) for the ELM UART, or raise LinkError."""

    def props(ch):
        return set(ch.properties)

    def from_service(svc):
        chars = list(svc.characteristics)
        notify = next((c for c in chars if props(c) & {"notify", "indicate"}), None)
        write = next((c for c in chars if props(c) & {"write-without-response"}), None) or next(
            (c for c in chars if "write" in props(c)), None
        )
        if notify and write:
            return write, notify, "write-without-response" not in props(write)
        return None

    svcs = [s for s in services if not str(s.uuid).lower().startswith(_STD_GATT)]
    known = {u: i for i, u in enumerate(BLE_UART_SERVICES)}
    svcs.sort(key=lambda s: known.get(str(s.uuid).lower(), len(known)))
    for svc in svcs:
        if hit := from_service(svc):
            return hit
    raise LinkError("no UART-style characteristics on this BLE device (not an ELM327?)")


class BleLink:
    kind = "ble"

    def __init__(self, address: str):
        self.address = address
        self._loop = _Loop.get()
        self._client = None
        self._buf = bytearray()
        self._prompt: asyncio.Event | None = None
        self._lost = False

    @property
    def is_open(self) -> bool:
        return self._client is not None and not self._lost

    def open(self) -> None:
        self.close()
        self._loop.run(self._open(), 30)

    async def _open(self):
        from bleak import BleakClient

        self._lost = False
        self._prompt = asyncio.Event()
        log.info("BLE %s: connecting (timeout=20s)", self.address)
        client = BleakClient(self.address, disconnected_callback=self._on_disconnect, timeout=20)
        try:
            await client.connect()
            for svc in client.services:
                chars_desc = ", ".join(f"{c.uuid}({','.join(c.properties)})" for c in svc.characteristics)
                log.info("BLE %s GATT svc %s: [%s]", self.address, svc.uuid, chars_desc)
            self._write, notify, self._response = pick_chars(client.services)
            log.info(
                "BLE %s selected UART: write=%s notify=%s response=%s",
                self.address,
                self._write.uuid,
                notify.uuid,
                self._response,
            )
            await client.start_notify(notify, self._on_data)
        except LinkError as e:
            log.info("BLE %s link error: %s", self.address, e)
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - preserve original connect error
                pass
            raise
        except Exception as e:  # bleak raises its own and OS errors; all mean "cannot use this link"
            log.info("BLE %s connect failed (%s): %s", self.address, type(e).__name__, e)
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001 - preserve original connect error
                pass
            raise LinkError(f"BLE {self.address}: {e}") from e
        self._client = client

    def _on_disconnect(self, _client) -> None:
        log.warning("BLE %s: disconnected callback fired", self.address)
        self._lost = True
        if self._prompt:
            self._prompt.set()

    def _on_data(self, _char, data: bytearray) -> None:
        self._buf += data
        if b">" in data:
            self._prompt.set()

    def transact(self, cmd: str, timeout: float) -> str:
        if not self._client or self._lost:
            raise LinkError("BLE link down")
        try:
            return self._loop.run(self._transact(cmd, timeout), timeout + 2)
        except LinkError:
            raise
        except Exception as e:
            raise LinkError(f"{cmd}: {e}") from e

    async def _transact(self, cmd: str, timeout: float) -> str:
        self._buf.clear()
        self._prompt.clear()
        log.debug("BLE %s TX: %r", self.address, cmd)
        await self._client.write_gatt_char(self._write, (cmd + "\r").encode("ascii"), response=self._response)
        try:
            await asyncio.wait_for(self._prompt.wait(), timeout)
        except asyncio.TimeoutError as e:
            log.warning("BLE %s timeout on %s (>%.1fs)", self.address, cmd, timeout)
            raise LinkError(f"{cmd}: no reply in {timeout:.0f}s") from e
        if self._lost:
            log.warning("BLE %s link dropped during %s", self.address, cmd)
            raise LinkError("BLE link dropped")
        text = self._buf.decode("ascii", "replace")
        log.debug("BLE %s RX (%s): %r", self.address, cmd, text)
        return text

    def close(self) -> None:
        client, self._client = self._client, None
        if client:
            try:
                self._loop.run(client.disconnect(), 10)
            except Exception as e:  # noqa: BLE001 - best effort
                log.debug("BLE disconnect: %s", e)


def open_link(address: str, kind: str, channel: int | None = None):
    """Open a link of the given kind. Unknown kind: try Classic, then BLE."""
    log.info("open_link(%s, kind=%r, channel=%r)", address, kind, channel)
    kinds = [kind] if kind in ("classic", "ble") else ["classic", "ble"]
    errors = []
    for i, k in enumerate(kinds):
        if k == "ble" and not available():
            errors.append("BLE needs bleak (apt install python3-bleak)")
            continue
        log.info("trying %s transport for %s", k, address)
        if k == "classic":
            link = RfcommLink(address, channel)
            try:
                link.open()
                _paired_ok.add(address.upper())
                return link
            except LinkError as e:
                err = e
                if address.upper() not in _paired_ok and _has_dbus():
                    try:
                        pair(address)
                    except LinkError as pe:
                        log.info("pairing %s skipped: %s", address, pe)
                    else:
                        try:
                            link.open()
                            _paired_ok.add(address.upper())
                            return link
                        except LinkError as e2:
                            err = e2
                log.info("%s transport failed for %s: %s", k, address, err)
                errors.append(str(err))
        else:
            link = BleLink(address)
            try:
                link.open()
                return link
            except LinkError as e:
                log.info("%s transport failed for %s: %s", k, address, e)
                errors.append(str(e))
        if i + 1 < len(kinds):
            time.sleep(0.5)
    msg = "; ".join(errors)
    log.warning("open_link(%s) failed: %s", address, msg)
    raise LinkError(msg)


# ---------------------------------------------------------------- discovery and pairing (BlueZ D-Bus)


async def _bluez(bus, path: str):
    intro = await bus.introspect("org.bluez", path)
    return bus.get_proxy_object("org.bluez", path, intro)


async def _objects(bus) -> dict:
    root = await _bluez(bus, "/")
    return await root.get_interface("org.freedesktop.DBus.ObjectManager").call_get_managed_objects()


async def _adapter(bus):
    from dbus_fast import Variant

    objs = await _objects(bus)
    path = next((p for p, i in objs.items() if "org.bluez.Adapter1" in i), None)
    if not path:
        raise LinkError("no Bluetooth controller")
    obj = await _bluez(bus, path)
    props = obj.get_interface("org.freedesktop.DBus.Properties")
    await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
    all_props = await props.call_get_all("org.bluez.Adapter1")
    pval = lambda k, default=None: all_props[k].value if k in all_props else default  # noqa: E731
    log.info(
        "BlueZ adapter %s addr=%s name=%r powered=%s pairable=%s discovering=%s",
        path,
        pval("Address"),
        pval("Name"),
        pval("Powered"),
        pval("Pairable"),
        pval("Discovering"),
    )
    return obj.get_interface("org.bluez.Adapter1")


async def _scan_classic(seconds: float, include_all: bool = False) -> list[Candidate]:
    from dbus_fast import BusType, DBusError, Variant
    from dbus_fast.aio import MessageBus

    log.info("Classic BR/EDR scan started (%.1fs)", seconds)
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        adapter = await _adapter(bus)
        await adapter.call_set_discovery_filter({"Transport": Variant("s", "bredr")})
        try:
            await adapter.call_start_discovery()
        except DBusError as e:
            log.debug("Classic StartDiscovery: %s", e)  # already discovering
        await asyncio.sleep(seconds)
        try:
            await adapter.call_stop_discovery()
        except DBusError as e:
            log.debug("Classic StopDiscovery: %s", e)
        objs = await _objects(bus)
    finally:
        bus.disconnect()
    out = []
    seen = 0
    for ifaces in objs.values():
        d = ifaces.get("org.bluez.Device1")
        if not d:
            continue
        seen += 1
        val = lambda k, default=None: d[k].value if k in d else default  # noqa: E731
        addr = val("Address")
        name = val("Name") or val("Alias") or ""
        rssi = val("RSSI")
        paired = bool(val("Paired", False))
        uuids = [u.lower() for u in val("UUIDs", [])]
        spp = SPP_UUID in uuids
        obd_match = bool(spp or OBD_NAME.search(name))
        log.info(
            "Classic seen: %s name=%r rssi=%s paired=%s spp=%s obd_match=%s uuids=%s",
            addr,
            name,
            rssi,
            paired,
            spp,
            obd_match,
            uuids[:6],
        )
        if include_all or obd_match:
            out.append(Candidate(name, addr, "classic", rssi, paired, bool(OBD_NAME.search(name))))
    log.info("Classic scan complete: %d seen, %d returned (include_all=%s)", seen, len(out), include_all)
    return out


async def _scan_ble(seconds: float, include_all: bool = False) -> list[Candidate]:
    from bleak import BleakScanner

    log.info("BLE scan started (%.1fs)", seconds)
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    out = []
    seen = 0
    for dev, adv in found.values():
        seen += 1
        name = adv.local_name or dev.name or ""
        uuids = [u.lower() for u in adv.service_uuids]
        uart = any(u in BLE_UART_SERVICES for u in uuids)
        obd_match = bool(uart or OBD_NAME.search(name))
        log.info(
            "BLE seen: %s name=%r rssi=%s uart=%s obd_match=%s uuids=%s",
            dev.address,
            name,
            adv.rssi,
            uart,
            obd_match,
            uuids[:6],
        )
        if include_all or obd_match:
            out.append(Candidate(name, dev.address, "ble", adv.rssi, False, bool(OBD_NAME.search(name))))
    log.info("BLE scan complete: %d seen, %d returned (include_all=%s)", seen, len(out), include_all)
    return out


def scan(seconds: float = 5.0, include_all: bool = False) -> list[Candidate]:
    """BLE scan, then Classic discovery (they share the radio, so not in parallel). Ranked best first."""
    if not available():
        raise LinkError("adapter search needs bleak (apt install python3-bleak)")
    loop = _Loop.get()
    by_addr: dict[str, Candidate] = {}
    errors: list[str] = []
    ok = False
    for i, (label, coro_fn) in enumerate((("ble", _scan_ble), ("classic", _scan_classic))):
        if i > 0:
            time.sleep(0.3)
        try:
            for c in loop.run(coro_fn(seconds, include_all), seconds + 15):
                if c.address not in by_addr or c.paired:
                    by_addr[c.address] = c
            ok = True
        except Exception as e:  # noqa: BLE001 - try the other transport even if one failed
            log.warning("%s scan failed: %s", label, e)
            errors.append(f"{label}: {e}")
    if not ok:
        raise LinkError(f"adapter search failed: {'; '.join(errors)}")
    return rank(list(by_addr.values()))


def _agent_class():
    from dbus_fast.service import ServiceInterface, method

    class PinAgent(ServiceInterface):
        """Answers the legacy PIN prompt most ELM327 clones use. Accepts SSP confirmations."""

        def __init__(self):
            super().__init__("org.bluez.Agent1")
            self.pin = PINS[0]

        @method()
        def Release(self):  # noqa: N802 - D-Bus names
            log.debug("PinAgent Release")

        @method()
        def RequestPinCode(self, device: "o") -> "s":  # noqa: F821, N802
            log.info("PinAgent RequestPinCode(%s) -> %s", device, self.pin)
            return self.pin

        @method()
        def RequestPasskey(self, device: "o") -> "u":  # noqa: F821, N802
            log.info("PinAgent RequestPasskey(%s) -> %s", device, self.pin)
            return int(self.pin)

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):  # noqa: F821, N802
            log.info("PinAgent DisplayPasskey(%s, %06d, entered=%d)", device, passkey, entered)

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):  # noqa: F821, N802
            log.info("PinAgent DisplayPinCode(%s, %s)", device, pincode)

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):  # noqa: F821, N802
            log.info("PinAgent RequestConfirmation(%s, %06d) -> accepted", device, passkey)

        @method()
        def RequestAuthorization(self, device: "o"):  # noqa: F821, N802
            log.info("PinAgent RequestAuthorization(%s) -> accepted", device)

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):  # noqa: F821, N802
            log.info("PinAgent AuthorizeService(%s, %s) -> accepted", device, uuid)

        @method()
        def Cancel(self):  # noqa: N802
            log.info("PinAgent Cancel")

    return PinAgent


async def _find_device_path(bus, address: str) -> tuple[str | None, dict | None]:
    objs = await _objects(bus)
    target = address.upper()
    for p, i in objs.items():
        d = i.get("org.bluez.Device1")
        if d and d["Address"].value.upper() == target:
            return p, d
    return None, None


async def _pair(address: str) -> None:
    from dbus_fast import BusType, DBusError, Variant
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        adapter = await _adapter(bus)
        path, dev_props = await _find_device_path(bus, address)
        if not path:
            log.info("%s not in BlueZ cache; running targeted BR/EDR discovery (up to 6s)", address)
            try:
                await adapter.call_set_discovery_filter({"Transport": Variant("s", "bredr")})
                try:
                    await adapter.call_start_discovery()
                except DBusError as e:
                    log.debug("targeted StartDiscovery: %s", e)
                deadline = asyncio.get_running_loop().time() + 6.0
                while asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.5)
                    path, dev_props = await _find_device_path(bus, address)
                    if path:
                        log.info("%s found by targeted discovery at %s", address, path)
                        break
            finally:
                try:
                    await adapter.call_stop_discovery()
                except DBusError as e:
                    log.debug("targeted StopDiscovery: %s", e)
        if not path:
            raise LinkError("device not found by BlueZ Classic discovery")

        val = lambda k, default=None: dev_props[k].value if (dev_props and k in dev_props) else default  # noqa: E731
        uuids = [u.lower() for u in val("UUIDs", [])]
        addr_type = (val("AddressType") or "").lower()
        log.info(
            "BlueZ Device1 %s: name=%r addr_type=%s paired=%s trusted=%s connected=%s rssi=%s uuids=%s",
            address,
            val("Name") or val("Alias"),
            val("AddressType"),
            val("Paired"),
            val("Trusted"),
            val("Connected"),
            val("RSSI"),
            uuids[:8],
        )
        if addr_type == "random" or (any(u in BLE_UART_SERVICES for u in uuids) and SPP_UUID not in uuids):
            log.info("skipping Classic pairing for %s: appears BLE-only (addr_type=%s)", address, addr_type or "?")
            raise LinkError("BLE-only device")

        obj = await _bluez(bus, path)
        dev = obj.get_interface("org.bluez.Device1")
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        if (await props.call_get("org.bluez.Device1", "Paired")).value:
            _paired_ok.add(address.upper())
        else:
            agent = _agent_class()()
            bus.export(AGENT_PATH, agent)
            mgr = (await _bluez(bus, "/org/bluez")).get_interface("org.bluez.AgentManager1")
            await mgr.call_register_agent(AGENT_PATH, "KeyboardDisplay")
            try:
                await mgr.call_request_default_agent(AGENT_PATH)
            except DBusError as e:
                log.debug("RequestDefaultAgent: %s", e)
            try:
                last = None
                for pin in PINS:
                    agent.pin = pin
                    log.info("pairing %s with PIN %s", address, pin)
                    try:
                        await asyncio.wait_for(dev.call_pair(), 25)
                        log.info("paired %s with PIN %s", address, pin)
                        _paired_ok.add(address.upper())
                        break
                    except DBusError as e:
                        log.info("pairing %s PIN %s error: type=%s text=%s", address, pin, e.type, e.text)
                        if "AlreadyExists" in (e.type or ""):
                            _paired_ok.add(address.upper())
                            break
                        last = e
                        err_tag = f"{e.type or ''} {e.text or ''}".lower()
                        if any(
                            k in err_tag
                            for k in (
                                "pagetimeout",
                                "page timeout",
                                "connectionattemptfailed",
                                "notavailable",
                                "host is down",
                                "connection refused",
                            )
                        ):
                            break
                    except asyncio.TimeoutError:
                        log.info("pairing %s PIN %s timed out after 25s", address, pin)
                        raise LinkError("pairing timed out") from None
                else:
                    raise LinkError(f"pairing failed: {last.text if last else 'unknown'}")
            finally:
                try:
                    await mgr.call_unregister_agent(AGENT_PATH)
                except DBusError:
                    pass
                bus.unexport(AGENT_PATH)
        await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
    finally:
        bus.disconnect()


def pair(address: str) -> None:
    if not _has_dbus():
        raise LinkError("pairing needs dbus-fast")
    try:
        _Loop.get().run(_pair(address), 120)
    except LinkError:
        raise
    except Exception as e:
        raise LinkError(f"pairing {address}: {e}") from e
