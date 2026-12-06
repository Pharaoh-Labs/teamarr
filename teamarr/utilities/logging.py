"""Centralized logging configuration for Teamarr.

Provides structured logging with console and file output.
Call setup_logging() once at application startup.

Usage:
    # At startup (app.py)
    from teamarr.utilities.logging import setup_logging
    setup_logging()

    # In any module (standard Python pattern)
    import logging
    logger = logging.getLogger(__name__)
    logger.info("[MODULE] Something happened: %s", value)

Environment variables:
    LOG_LEVEL: DEBUG, INFO, WARNING, ERROR, CRITICAL (default: INFO)
    LOG_DIR: Directory for log files (default: ./logs or /app/data/logs in Docker)
    LOG_FORMAT: "text" or "json" (default: text)
"""

import gzip
import json
import logging
import os
import re
import shutil
import sys
import threading
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import ParamSpec, TypeVar

from teamarr.config import VERSION

_P = ParamSpec("_P")
_R = TypeVar("_R")

# Track if logging has been configured
_configured = False

# The log files (#1344). ``teamarr.log`` is the full DEBUG record, and on an
# install with many sources one run writes about 20 MB of it; the INFO file
# holds the run and source summaries only, so they outlive the per-stream
# detail by weeks. Rotated files are gzipped (this text compresses about 20:1),
# which is what lets the counts be this high: the sizes are of the live file,
# a rotated one takes about a twentieth of that on disk.
MAIN_LOG = "teamarr.log"
INFO_LOG = "teamarr_info.log"
ERROR_LOG = "teamarr_errors.log"
MAIN_LOG_BYTES = 20 * 1024 * 1024
MAIN_LOG_BACKUPS = 50
INFO_LOG_BYTES = 10 * 1024 * 1024
INFO_LOG_BACKUPS = 20
ERROR_LOG_BYTES = 10 * 1024 * 1024
ERROR_LOG_BACKUPS = 3

# What a line was written for: the run, the source being processed (#1344).
# Held as a tuple of pairs so a worker thread can be handed the same value.
_log_fields: ContextVar[tuple[tuple[str, object], ...]] = ContextVar("log_fields", default=())


@contextmanager
def log_context(**fields: object):
    """Stamp every line written inside the block with ``key=value`` fields.

    Nested blocks add to the outer ones (a source inside a run), and a field
    given as None is left out. A thread started inside the block does not see
    the fields; wrap what it runs in ``carry_log_context``.
    """
    merged = dict(_log_fields.get())
    merged.update({k: v for k, v in fields.items() if v is not None})
    token = _log_fields.set(tuple(merged.items()))
    try:
        yield
    finally:
        _log_fields.reset(token)


def carry_log_context(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Wrap ``fn`` so a pool thread writes with the caller's log fields."""
    captured = _log_fields.get()

    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _log_fields.set(captured)
        try:
            return fn(*args, **kwargs)
        finally:
            _log_fields.reset(token)

    return wrapper


def _context_prefix() -> str:
    fields = _log_fields.get()
    if not fields:
        return ""
    return "[" + " ".join(f"{k}={v}" for k, v in fields) + "] "


class ContextFormatter(logging.Formatter):
    """Text formatter that puts the log fields in front of the message."""

    def format(self, record: logging.LogRecord) -> str:
        record.ctx = _context_prefix()
        return super().format(record)


class CompressedRotatingFileHandler(RotatingFileHandler):
    """A rotating file whose rotated copies are gzipped (``name.1.gz``)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.namer = lambda name: name + ".gz"
        self.rotator = _gzip_rotate


def _gzip_rotate(source: str, dest: str) -> None:
    """Compress ``source`` into ``dest`` and remove it.

    When the copy cannot be written (a full disk is the likely reason) the
    rotated text is dropped: left in place, the live file would grow without
    limit and every later line would try the same rotation again.
    """
    try:
        with open(source, "rb") as raw, gzip.open(dest, "wb", compresslevel=6) as packed:
            shutil.copyfileobj(raw, packed)
    except OSError:
        try:
            os.remove(dest)
        except OSError:
            pass
    os.remove(source)


_PLAIN_BACKUP = re.compile(r"\.\d+$")


def _compress_plain_backups(log_path: Path, filename: str) -> None:
    """Gzip rotated files left by a build that did not compress them.

    The handler only ever shifts ``name.N.gz``; an old ``name.N`` would
    otherwise stay on disk for ever. Runs before the handlers open.
    """
    try:
        candidates = sorted(log_path.glob(filename + ".*"))
    except OSError:
        return
    for path in candidates:
        if not _PLAIN_BACKUP.search(path.name):
            continue
        packed = path.with_name(path.name + ".gz")
        try:
            if packed.exists():
                path.unlink()
            else:
                _gzip_rotate(str(path), str(packed))
        except OSError:
            continue


# The console StreamHandler, kept for runtime level changes (#585). The file
# handlers are deliberately NOT adjustable: teamarr.log always captures DEBUG.
_console_handler: logging.Handler | None = None

# Levels offered by the runtime control. CRITICAL is omitted on purpose —
# silencing errors from the console is a footgun, not a verbosity setting.
RUNTIME_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


class JSONFormatter(logging.Formatter):
    """JSON formatter for structured logging.

    Useful for log aggregation systems (ELK, Loki, etc.)
    """

    def format(self, record: logging.LogRecord) -> str:
        log_data = {
            # Naive-UTC ISO + "Z" — matches the deprecated utcnow() output exactly;
            # inlined (not via tz helper) to keep this low-level formatter dep-free.
            "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line": record.lineno,
        }
        if fields := _log_fields.get():
            log_data["context"] = dict(fields)

        # Add exception info if present
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_data)


def _get_log_dir() -> Path:
    """Determine log directory with Docker awareness."""
    # 1. Explicit env var
    if env_dir := os.getenv("LOG_DIR"):
        return Path(env_dir)

    # 2. Docker environment (persisted volume)
    docker_path = Path("/app/data/logs")
    if docker_path.parent.exists():
        return docker_path

    # 3. Local development - project root/logs
    # Walk up from this file to find project root (where pyproject.toml is)
    current = Path(__file__).parent
    for _ in range(5):  # Max 5 levels up
        if (current / "pyproject.toml").exists():
            return current / "logs"
        current = current.parent

    # 4. Fallback to current directory
    return Path("logs")


def _get_log_level() -> int:
    """Get log level from environment."""
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    return getattr(logging, level_name, logging.INFO)


def _get_formatter(use_json: bool = False) -> logging.Formatter:
    """Get the appropriate formatter."""
    if use_json:
        return JSONFormatter()

    return ContextFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s:%(lineno)d | %(ctx)s%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


# Threads whose DEBUG records are dropped (#1081). The daily source-discovery
# scan matches ~66,000 streams through the same code a generation run uses and
# would write ~50 MB of per-stream DEBUG in three minutes — the whole rotating
# window — so an install kept about two hours of history and never the run that
# ran alongside the scan. The filter is per thread so a concurrent run's DEBUG
# still lands, and INFO and above from the quiet thread are untouched.
_quiet_threads: set[int] = set()
_quiet_lock = threading.Lock()


class _QuietDebugFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno > logging.DEBUG or record.thread not in _quiet_threads


@contextmanager
def quiet_debug():
    """Drop this thread's DEBUG records for the duration of the block."""
    ident = threading.get_ident()
    with _quiet_lock:
        _quiet_threads.add(ident)
    try:
        yield
    finally:
        with _quiet_lock:
            _quiet_threads.discard(ident)


def setup_logging(
    log_level: str | None = None,
    log_dir: str | Path | None = None,
    use_json: bool | None = None,
) -> None:
    """Initialize the logging system.

    Call this once at application startup. Safe to call multiple times
    (subsequent calls are no-ops).

    Args:
        log_level: Override LOG_LEVEL env var
        log_dir: Override LOG_DIR env var
        use_json: Override LOG_FORMAT env var (True for JSON output)
    """
    global _configured
    if _configured:
        return

    # Resolve configuration
    level = getattr(logging, (log_level or "").upper(), None) or _get_log_level()
    log_path = Path(log_dir) if log_dir else _get_log_dir()

    if use_json is None:
        use_json = os.getenv("LOG_FORMAT", "text").lower() == "json"

    # Create log directory
    log_path.mkdir(parents=True, exist_ok=True)

    # Get formatter
    formatter = _get_formatter(use_json)

    # === Console Handler ===
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    for name in (MAIN_LOG, INFO_LOG, ERROR_LOG):
        _compress_plain_backups(log_path, name)

    # === Main Log File (rotating, full DEBUG) ===
    file_handler = CompressedRotatingFileHandler(
        log_path / MAIN_LOG,
        maxBytes=MAIN_LOG_BYTES,
        backupCount=MAIN_LOG_BACKUPS,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)  # Always log DEBUG to file
    file_handler.setFormatter(formatter)
    file_handler.addFilter(_QuietDebugFilter())
    console_handler.addFilter(_QuietDebugFilter())

    # === Summary Log File (INFO and above, #1344) ===
    info_handler = CompressedRotatingFileHandler(
        log_path / INFO_LOG,
        maxBytes=INFO_LOG_BYTES,
        backupCount=INFO_LOG_BACKUPS,
        encoding="utf-8",
    )
    info_handler.setLevel(logging.INFO)
    info_handler.setFormatter(formatter)

    # === Error Log File (errors only) ===
    error_handler = CompressedRotatingFileHandler(
        log_path / ERROR_LOG,
        maxBytes=ERROR_LOG_BYTES,
        backupCount=ERROR_LOG_BACKUPS,
        encoding="utf-8",
    )
    error_handler.setLevel(logging.ERROR)
    error_handler.setFormatter(formatter)

    # Keep a handle for runtime level changes (#585)
    global _console_handler
    _console_handler = console_handler

    # === Configure Root Logger ===
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)  # Handlers filter from here

    # Remove any existing handlers (in case of reload)
    root_logger.handlers.clear()

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(info_handler)
    root_logger.addHandler(error_handler)

    # === Quiet Noisy Loggers ===
    noisy_loggers = [
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "hpack",
        "watchfiles",
    ]
    for name in noisy_loggers:
        logging.getLogger(name).setLevel(logging.WARNING)

    # Keep uvicorn.error at INFO for startup messages
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)

    _configured = True

    # Log startup info

    logger = logging.getLogger("teamarr")
    logger.info("[STARTUP] " + "=" * 60)
    logger.info("[STARTUP] Teamarr %s - Dynamic EPG Generator for Sports Channels", VERSION)
    logger.info("[STARTUP] " + "=" * 60)
    logger.info("[STARTUP] Log level: %s", logging.getLevelName(level))
    logger.info("[STARTUP] Log directory: %s", log_path)
    logger.info("[STARTUP] Log format: %s", "JSON" if use_json else "text")
    logger.info("[STARTUP] " + "=" * 60)


def default_log_level() -> str:
    """The configured startup level name (LOG_LEVEL env, default INFO)."""
    return logging.getLevelName(_get_log_level())


def get_console_log_level() -> str:
    """The console handler's current minimum level name."""
    if _console_handler is not None:
        return logging.getLevelName(_console_handler.level)
    return default_log_level()


def set_console_log_level(level_name: str) -> str:
    """Set the console handler's minimum at runtime (#585).

    Runtime-only by design (*arr-style temporary debug): a restart returns
    to the LOG_LEVEL default. File handlers are untouched — teamarr.log
    always captures DEBUG regardless of this setting.

    Returns the applied level name; raises ValueError for unknown levels
    and RuntimeError when logging was never configured.
    """
    normalized = level_name.upper()
    if normalized not in RUNTIME_LOG_LEVELS:
        raise ValueError(f"invalid log level: {level_name!r}")
    if _console_handler is None:
        raise RuntimeError("logging is not configured")
    _console_handler.setLevel(getattr(logging, normalized))
    return normalized
