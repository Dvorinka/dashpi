"""Diagnostic logging: in-memory ring buffer for the phone app and safe rotating file persistence."""

import logging
import logging.handlers
import sys
import threading
from collections import deque

FMT = "%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s: %(message)s"
DATEFMT = "%H:%M:%S"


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
    """Rotating file handler that ignores OSError (e.g. read-only bootfs or card removal)."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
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
    """Idempotently attach RING to dashpi and bleak loggers."""
    dash = logging.getLogger("dashpi")
    if dash.level == logging.NOTSET or dash.level > logging.DEBUG:
        dash.setLevel(logging.DEBUG)
    if RING not in dash.handlers:
        dash.addHandler(RING)

    bleak = logging.getLogger("bleak")
    if bleak.level == logging.NOTSET or bleak.level > logging.INFO:
        bleak.setLevel(logging.INFO)
    if RING not in bleak.handlers:
        bleak.addHandler(RING)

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

    dash = logging.getLogger("dashpi")
    bleak = logging.getLogger("bleak")
    if _file_handler is not None:
        for lg in (dash, bleak):
            if _file_handler in lg.handlers:
                lg.removeHandler(_file_handler)
        try:
            _file_handler.close()
        except OSError:
            pass
        _file_handler = None

    _log_file = log_file
    if log_file:
        fh = SafeRotatingFileHandler(log_file, maxBytes=256 * 1024, backupCount=1, encoding="utf-8", delay=True)
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter(FMT, DATEFMT))
        dash.addHandler(fh)
        bleak.addHandler(fh)
        _file_handler = fh

    return RING


def get_lines(n: int = 300) -> list[str]:
    return RING.tail(n)


def get_text(n: int = 300) -> str:
    return RING.text(n)


def get_log_file() -> str | None:
    return _log_file
