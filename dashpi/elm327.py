"""ELM327 protocol over any byte link (bt.RfcommLink or bt.BleLink)."""

import logging
import re
import time

from .bt import LinkError

__all__ = ["Elm327", "EcuOffline", "LinkError", "parse_response", "parse_volts", "parse_supported"]

log = logging.getLogger(__name__)

_last_offline_warn = 0.0  # monotonic time of the last ECU-offline marker warning (throttle)


class EcuOffline(Exception):
    """Adapter answers, but nothing on the car bus does (ignition off, wrong protocol)."""


# Substrings in an ELM reply that mean the bus is dead, not that one PID is unsupported.
OFFLINE_MARKERS = ("UNABLE TO CONNECT", "CAN ERROR", "BUS ERROR", "BUS INIT", "STOPPED", "LV RESET", "ERR")

_FRAME = re.compile(r"[0-9A-F]:([0-9A-F]+)")  # ISO-TP multi-frame line, e.g. "0:62114F0123"
_LENGTH = re.compile(r"[0-9A-F]{3}")  # multi-frame byte-count line, e.g. "00E"
_HEX = re.compile(r"(?:[0-9A-F]{2})+")
_VOLTS = re.compile(r"(\d+(?:\.\d+)?)\s*V")


def parse_response(cmd: str, text: str) -> bytes | None:
    """Turn an ELM reply to an OBD/UDS request into the payload after the echoed mode+PID.

    Returns None for "NO DATA", "?", negative responses (7F ..) and anything unexpected.
    Raises EcuOffline when the reply says the bus itself is down.
    Expects ATE0 ATS0 ATH0 (no echo, no spaces, no headers).
    """
    lines = [ln.strip().upper() for ln in text.replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln and ln != ">" and not ln.startswith("SEARCHING")]
    joined = " ".join(lines)
    if any(m in joined for m in OFFLINE_MARKERS):
        global _last_offline_warn
        now = time.monotonic()
        if now - _last_offline_warn >= 60.0:  # engine-off periods poll for minutes; warn once a minute, not per query
            _last_offline_warn = now
            log.warning("ECU offline marker on %s: %s", cmd, joined)
        raise EcuOffline(joined)

    hexstr = ""
    for ln in lines:
        ln = ln.replace(" ", "").rstrip(">")
        if m := _FRAME.fullmatch(ln):
            hexstr += m.group(1)
        elif _LENGTH.fullmatch(ln):
            continue
        elif _HEX.fullmatch(ln):
            hexstr += ln
        else:
            return None
    if not hexstr:
        return None

    data = bytes.fromhex(hexstr)
    req = bytes.fromhex(cmd)
    echo = bytes([req[0] + 0x40]) + req[1:]
    if not data.startswith(echo):
        return None  # 7F negative response, or another module talking
    return data[len(echo):]


def parse_volts(text: str) -> float | None:
    m = _VOLTS.search(text)
    return float(m.group(1)) if m else None


def parse_supported(base: int, payload: bytes) -> set[int]:
    """Mode 01 'supported PIDs' bitmap: 4 bytes, MSB first, bit 31 = PID base+1."""
    bits = int.from_bytes(payload[:4], "big")
    return {base + i + 1 for i in range(32) if bits & (1 << (31 - i))}


class Elm327:
    last_raw = ""
    last_cmd = ""
    def __init__(self, link_factory, timeout: float = 3.0, protocol: str = "6"):
        """link_factory() returns an unopened link; called on every (re)connect."""
        self.link_factory, self.timeout, self.protocol = link_factory, timeout, protocol
        self.link = None
        self.version = ""
        self._header: str | None = None
        self._single_reply = True  # "010C1": tell the ELM to stop after one ECU answers (faster)

    def connect(self) -> None:
        self.close()
        self.link = self.link_factory()
        if not getattr(self.link, "is_open", False):
            self.link.open()
        self._header = None
        ati = ""
        banner = self._cmd("ATZ", timeout=5)  # full reset, prints the version banner
        log.info("ELM init ATZ -> %r", banner.strip())
        if "ELM" not in banner.upper():
            ati = self._cmd("ATI")
            log.info("ELM init ATI -> %r", ati.strip())
            if "ELM" not in ati.upper():
                raise LinkError(f"not an ELM327 (answered {banner.strip()!r})")
        self.version = next(
            (ln.strip() for ln in f"{banner}\n{ati}".replace("\r", "\n").split("\n") if "ELM" in ln.upper()),
            "ELM327",
        )
        # ATSP6 = ISO 15765-4 CAN 11-bit 500k, what VAG MQB/PQ diesels use. Skips the slow auto-search.
        for c in ("ATE0", "ATL0", "ATS0", "ATH0"):
            self._expect_ok(c, quiet=False)
        at1 = self._cmd("ATAT1")
        log.info("ELM init ATAT1 -> %r", at1.strip())
        if "OK" not in at1:
            log.warning("ELM init ATAT1 rejected (%r); continuing", at1.strip())
        self._expect_ok(f"ATSP{self.protocol}", quiet=False)
        log.info("%s ready over %s", self.version, getattr(self.link, "kind", "link"))

    def close(self) -> None:
        if self.link:
            self.link.close()
        self.link = None

    def query(self, header: str, cmd: str, timeout: float | None = None, session: str | None = None) -> bytes | str | None:
        """AT commands return the raw text. OBD/UDS commands return the parsed payload or None.

        session="ext" wraps the query in an extended diagnostic session (10 03 ... 10 01):
        several VAG DPF DIDs (e.g. 22114F on EA288) only answer there and get 7F2231 otherwise.
        """
        if cmd.upper().startswith("AT"):
            return self._cmd(cmd)
        if session == "ext":
            try:
                self._cmd("1003", timeout)
            except Exception:  # noqa: BLE001 - best effort; the query itself reports real failures
                log.debug("extended session enter failed", exc_info=True)
            try:
                return self._query_plain(header, cmd, timeout)
            finally:
                try:
                    self._cmd("1001", timeout)
                except Exception:  # noqa: BLE001
                    pass
        return self._query_plain(header, cmd, timeout)

    def _query_plain(self, header: str, cmd: str, timeout: float | None = None) -> bytes | str | None:
        self.last_cmd = cmd
        self._set_header(header)
        if self._single_reply and header.upper() != "7DF" and cmd.upper().startswith("01"):
            reply = self._cmd(cmd + "1", timeout)
            if "?" not in reply.replace(">", " ").split():
                return parse_response(cmd, reply)
            self._single_reply = False  # old clone without response-count support
            log.info("adapter ignores response counts; using plain requests")
        return parse_response(cmd, self._cmd(cmd, timeout))

    def _set_header(self, header: str) -> None:
        if header == self._header:
            return
        rx = "" if header.upper() == "7DF" else f"{int(header, 16) + 8:03X}"
        log.info("setting CAN header ATSH%s / ATCRA%s", header, rx)
        self._expect_ok(f"ATSH{header}")
        # shortcut: rx = tx + 8 only holds for 11-bit 7E0..7E7 style IDs; add an "rx" field for 29-bit.
        self._expect_ok(f"ATCRA{rx}")  # bare ATCRA resets the filter for broadcast
        self._header = header

    def _expect_ok(self, cmd: str, quiet: bool = True) -> None:
        reply = self._cmd(cmd)
        if not quiet:
            log.info("ELM init %s -> %r", cmd, reply.strip())
        if "OK" not in reply:
            raise LinkError(f"{cmd} -> {reply.strip()!r}")

    def _cmd(self, cmd: str, timeout: float | None = None) -> str:
        if not self.link:
            raise LinkError("not connected")
        log.debug("ELM TX: %s", cmd)
        reply = self.link.transact(cmd, timeout or self.timeout).replace("\x00", "")
        log.debug("ELM RX (%s): %r", cmd, reply.strip())
        self.last_raw = " ".join(reply.replace(">", " ").split())[:80]
        return reply
