"""Bluetooth: adapter discovery, PIN pairing, and two byte links to an ELM327.

- RfcommLink: Bluetooth Classic SPP (most ELM327 clones, Vgate iCar Pro "BT 3.0"), stdlib socket.
- BleLink: Bluetooth Low Energy (Vgate iCar Pro "BT 4.0", vLinker, many iOS-ready adapters), bleak.
  The UART characteristics are found automatically, so no per-brand UUIDs need configuring.

Discovery and pairing talk to BlueZ over D-Bus through dbus-fast (installed with bleak). Both are
optional: without them, a Classic adapter with a configured MAC still works.
"""

import asyncio
import concurrent.futures
import logging
import re
import socket
import threading
from dataclasses import asdict, dataclass

log = logging.getLogger(__name__)

OBD_NAME = re.compile(r"obd|elm|vgate|icar|v-?link|vlinker|konnwei|veepeak|obdlink|carista|kiwi", re.I)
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


def available() -> bool:
    try:
        import bleak  # noqa: F401
        import dbus_fast  # noqa: F401
    except ImportError:
        return False
    return True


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

    def open(self) -> None:
        self.close()
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise LinkError("this Python was built without Bluetooth sockets (use Raspberry Pi OS's python3)")
        errors = []
        for ch in [self.channel] if self.channel else [1, 2, 3]:  # SPP is nearly always channel 1
            try:
                s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            except OSError as e:
                raise LinkError(f"cannot create RFCOMM socket: {e}") from e
            s.settimeout(10)
            try:
                s.connect((self.address, ch))
            except OSError as e:
                s.close()
                errors.append(f"ch{ch}: {e.strerror or e}")
                continue
            self._sock, self.channel = s, ch
            return
        raise LinkError(f"RFCOMM {self.address}: {'; '.join(errors)}")

    def transact(self, cmd: str, timeout: float) -> str:
        s = self._sock
        if not s:
            raise LinkError("not connected")
        try:
            s.setblocking(False)  # drop late bytes from an earlier timed-out reply
            try:
                while s.recv(512):
                    pass
            except (BlockingIOError, InterruptedError):
                pass
            s.settimeout(timeout)
            s.sendall(cmd.encode("ascii") + b"\r")
            buf = b""
            while b">" not in buf:
                chunk = s.recv(512)
                if not chunk:
                    raise LinkError("adapter closed the connection")
                buf += chunk
        except OSError as e:  # includes socket timeout
            self.close()
            raise LinkError(f"{cmd}: {e}") from e
        return buf.decode("ascii", "replace")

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

    def open(self) -> None:
        self.close()
        self._loop.run(self._open(), 30)

    async def _open(self):
        from bleak import BleakClient

        self._lost = False
        self._prompt = asyncio.Event()
        client = BleakClient(self.address, disconnected_callback=self._on_disconnect, timeout=20)
        try:
            await client.connect()
            self._write, notify, self._response = pick_chars(client.services)
            await client.start_notify(notify, self._on_data)
        except LinkError:
            await client.disconnect()
            raise
        except Exception as e:  # bleak raises its own and OS errors; all mean "cannot use this link"
            await client.disconnect()
            raise LinkError(f"BLE {self.address}: {e}") from e
        self._client = client

    def _on_disconnect(self, _client) -> None:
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
        await self._client.write_gatt_char(self._write, (cmd + "\r").encode("ascii"), response=self._response)
        try:
            await asyncio.wait_for(self._prompt.wait(), timeout)
        except asyncio.TimeoutError as e:
            raise LinkError(f"{cmd}: no reply in {timeout:.0f}s") from e
        if self._lost:
            raise LinkError("BLE link dropped")
        return self._buf.decode("ascii", "replace")

    def close(self) -> None:
        client, self._client = self._client, None
        if client:
            try:
                self._loop.run(client.disconnect(), 10)
            except Exception as e:  # noqa: BLE001 - best effort
                log.debug("BLE disconnect: %s", e)


def open_link(address: str, kind: str, channel: int | None = None):
    """Open a link of the given kind. Unknown kind: try Classic, then BLE."""
    errors = []
    for k in [kind] if kind in ("classic", "ble") else ["classic", "ble"]:
        if k == "ble" and not available():
            errors.append("BLE needs bleak (apt install python3-bleak)")
            continue
        if k == "classic" and available():
            try:
                pair(address)
            except LinkError as e:
                log.info("pairing %s skipped: %s", address, e)
        link = RfcommLink(address, channel) if k == "classic" else BleLink(address)
        try:
            link.open()
            return link
        except LinkError as e:
            errors.append(str(e))
    raise LinkError("; ".join(errors))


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
    return obj.get_interface("org.bluez.Adapter1")


async def _scan_classic(seconds: float) -> list[Candidate]:
    from dbus_fast import BusType, DBusError, Variant
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        adapter = await _adapter(bus)
        await adapter.call_set_discovery_filter({"Transport": Variant("s", "bredr")})
        try:
            await adapter.call_start_discovery()
        except DBusError:
            pass  # already discovering
        await asyncio.sleep(seconds)
        try:
            await adapter.call_stop_discovery()
        except DBusError:
            pass
        objs = await _objects(bus)
    finally:
        bus.disconnect()
    out = []
    for ifaces in objs.values():
        d = ifaces.get("org.bluez.Device1")
        if not d:
            continue
        val = lambda k, default=None: d[k].value if k in d else default  # noqa: E731
        name = val("Name") or val("Alias") or ""
        spp = SPP_UUID in [u.lower() for u in val("UUIDs", [])]
        if spp or OBD_NAME.search(name):
            out.append(Candidate(name, val("Address"), "classic", val("RSSI"), bool(val("Paired", False)),
                                 bool(OBD_NAME.search(name))))
    return out


async def _scan_ble(seconds: float) -> list[Candidate]:
    from bleak import BleakScanner

    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    out = []
    for dev, adv in found.values():
        name = adv.local_name or dev.name or ""
        uart = any(u.lower() in BLE_UART_SERVICES for u in adv.service_uuids)
        if uart or OBD_NAME.search(name):
            out.append(Candidate(name, dev.address, "ble", adv.rssi, False, bool(OBD_NAME.search(name))))
    return out


def scan(seconds: float = 6.0) -> list[Candidate]:
    """BLE scan, then Classic discovery (they share the radio, so not in parallel). Ranked best first."""
    if not available():
        raise LinkError("adapter search needs bleak (apt install python3-bleak)")
    loop = _Loop.get()
    by_addr: dict[str, Candidate] = {}
    try:
        for c in loop.run(_scan_ble(seconds), seconds + 15):
            by_addr[c.address] = c
        for c in loop.run(_scan_classic(seconds), seconds + 15):
            if c.address not in by_addr or c.paired:  # a paired SPP device is Classic even if it also advertises LE
                by_addr[c.address] = c
    except LinkError:
        raise
    except Exception as e:  # bleak/dbus/OS errors (no controller, BlueZ down, no permission) end the search
        raise LinkError(f"adapter search failed: {e}") from e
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
            pass

        @method()
        def RequestPinCode(self, device: "o") -> "s":  # noqa: F821, N802
            return self.pin

        @method()
        def RequestPasskey(self, device: "o") -> "u":  # noqa: F821, N802
            return int(self.pin)

        @method()
        def DisplayPasskey(self, device: "o", passkey: "u", entered: "q"):  # noqa: F821, N802
            pass

        @method()
        def DisplayPinCode(self, device: "o", pincode: "s"):  # noqa: F821, N802
            pass

        @method()
        def RequestConfirmation(self, device: "o", passkey: "u"):  # noqa: F821, N802
            pass

        @method()
        def RequestAuthorization(self, device: "o"):  # noqa: F821, N802
            pass

        @method()
        def AuthorizeService(self, device: "o", uuid: "s"):  # noqa: F821, N802
            pass

        @method()
        def Cancel(self):  # noqa: N802
            pass

    return PinAgent


async def _pair(address: str) -> None:
    from dbus_fast import BusType, DBusError, Variant
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        objs = await _objects(bus)
        path = next((p for p, i in objs.items() if "org.bluez.Device1" in i
                     and i["org.bluez.Device1"]["Address"].value.upper() == address.upper()), None)
        if not path:
            raise LinkError("device not known to BlueZ yet; search for adapters first")
        obj = await _bluez(bus, path)
        dev = obj.get_interface("org.bluez.Device1")
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        if not (await props.call_get("org.bluez.Device1", "Paired")).value:
            agent = _agent_class()()
            bus.export(AGENT_PATH, agent)
            mgr = (await _bluez(bus, "/org/bluez")).get_interface("org.bluez.AgentManager1")
            await mgr.call_register_agent(AGENT_PATH, "KeyboardDisplay")
            try:
                last = None
                for pin in PINS:
                    agent.pin = pin
                    try:
                        await asyncio.wait_for(dev.call_pair(), 25)
                        log.info("paired %s with PIN %s", address, pin)
                        break
                    except DBusError as e:
                        if "AlreadyExists" in (e.type or ""):
                            break
                        last = e
                else:
                    raise LinkError(f"pairing failed: {last.text if last else 'unknown'}")
            finally:
                await mgr.call_unregister_agent(AGENT_PATH)
        await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
    finally:
        bus.disconnect()


def pair(address: str) -> None:
    if not available():
        raise LinkError("pairing needs bleak/dbus-fast")
    try:
        _Loop.get().run(_pair(address), 120)
    except LinkError:
        raise
    except Exception as e:
        raise LinkError(f"pairing {address}: {e}") from e
