"""Log lines with time, level, component and message. Each component has its own level.

Each component is a logger ``claude_server.<component>``. Use ``get(component)``.
The loggers pass all levels. The log file gets all lines (DEBUG and higher).
The level of a component applies only to handlers added with ``by_level=True``, e.g. the agent stream.
"""
from __future__ import annotations

import logging
import logging.handlers
from collections.abc import Iterable, Mapping
from pathlib import Path

ROOT = "claude_server"
LEVELS = ("ERROR", "WARNING", "INFO", "DEBUG")
FORMAT = "%(asctime)s %(levelname)s %(component)s %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
FILE_MAX_BYTES = 5 * 1024 * 1024
FILE_BACKUPS = 5

_levels: dict[str, int] = {}


class _LevelFilter(logging.Filter):
    """Pass a line only at or above the level of its component."""

    def filter(self, record: logging.LogRecord) -> bool:
        component = getattr(record, "component", record.name)
        return record.levelno >= _levels.get(component, logging.INFO)


class _ComponentFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        record.component = name[len(ROOT) + 1:] if name.startswith(ROOT + ".") else name
        return True


class OneLineFormatter(logging.Formatter):
    """Each record is one line: a line break in the message becomes the two characters ``\\n``.

    A filter by time or by level then keeps the whole message. A traceback stays on its own lines.
    """

    def formatMessage(self, record: logging.LogRecord) -> str:
        return super().formatMessage(record).replace("\r", "").replace("\n", "\\n")


def formatter() -> logging.Formatter:
    return OneLineFormatter(FORMAT, DATE_FORMAT)


def get(component: str) -> logging.Logger:
    return logging.getLogger(f"{ROOT}.{component}")


def set_level(component: str, level: str) -> None:
    name = str(level).upper()
    if name not in LEVELS:
        raise ValueError(f"unknown log level '{level}'")
    _levels[component] = logging.getLevelNamesMapping()[name]
    get(component).setLevel(logging.DEBUG)


def add_handler(handler: logging.Handler, by_level: bool = False) -> None:
    """Send the lines of all components to one more destination.

    ``by_level``: send only the lines at or above the level of each component.
    """
    handler.setFormatter(formatter())
    handler.addFilter(_ComponentFilter())
    if by_level:
        handler.addFilter(_LevelFilter())
    logging.getLogger(ROOT).addHandler(handler)


def remove_handler(handler: logging.Handler) -> None:
    logging.getLogger(ROOT).removeHandler(handler)


def setup(levels: Mapping[str, str], log_file: Path | None, components: Iterable[str] = ()) -> None:
    """Set the level of each component and open the log file.

    The file gets all lines. It rotates at FILE_MAX_BYTES and keeps FILE_BACKUPS old files.
    """
    root = logging.getLogger(ROOT)
    root.setLevel(logging.DEBUG)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    _levels.clear()
    for component in set(components) | set(levels):
        set_level(component, levels.get(component, "INFO"))
    if log_file is not None:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        add_handler(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=FILE_MAX_BYTES, backupCount=FILE_BACKUPS, encoding="utf-8"))
