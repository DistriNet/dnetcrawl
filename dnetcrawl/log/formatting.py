"""Log output for applications: handler filter, formatters and
`setup_logging`. The library itself never uses it."""

import json
import logging
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import IO, Literal

from dnetcrawl.log.context import (
    EVENTS_LOGGER,
    RESERVED_FIELDS,
    get_log_context,
)


class ContextFilter(logging.Filter):
    """Adds the log context's fields to records; fields passed with `extra`
    win. Attach it to handlers: a logger's filters skip records of its child
    loggers."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in get_log_context().items():
            if key not in record.__dict__:
                setattr(record, key, value)
        return True


def record_fields(record: logging.LogRecord) -> dict[str, object]:
    """The record's structured fields: context, `extra` and event fields."""
    return {k: v for k, v in vars(record).items() if k not in RESERVED_FIELDS}


class JsonFormatter(logging.Formatter):
    """One JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "src": f"{record.module}:{record.funcName}:{record.lineno}",
            "thread": record.threadName,
        }
        for key, value in record_fields(record).items():
            data.setdefault(key, value)
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            data["stack"] = self.formatStack(record.stack_info)
        return json.dumps(data, default=repr, ensure_ascii=False)


_COLORS = {
    "DEBUG": "\033[94m",  # Blue
    "INFO": "\033[92m",  # Green
    "WARNING": "\033[93m",  # Yellow
    "ERROR": "\033[91m",  # Red
    "CRITICAL": "\033[95m",  # Magenta
}
_RESET = "\033[0m"
_DIM = "\033[90m"
_HIGHLIGHT = "\033[96m"


class ConsoleFormatter(logging.Formatter):
    """Lines for reading: time, level, logger, the command's short id, the
    message and the line's own fields as `key=value`.

    The log context's fields are left out, except on events, which sum up a
    command (`JsonFormatter` keeps them all). The short id is the start of
    `command_id`, the same for every attempt.
    """

    def __init__(self, colors: bool = True) -> None:
        super().__init__(datefmt="%H:%M:%S")
        self.colors = colors

    def format(self, record: logging.LogRecord) -> str:
        fields = record_fields(record)
        command_id = fields.get("command_id")
        # Formatted in the thread that logged, so this is the record's context.
        hidden = {} if record.name == EVENTS_LOGGER else get_log_context()
        line = " ".join(
            [
                self.__paint(self.formatTime(record, self.datefmt), _DIM),
                self.__paint(
                    record.levelname, _COLORS.get(record.levelname, "")
                ),
                self.__paint(record.name, _DIM),
                *(
                    [self.__paint(f"[{command_id!s:.8}]", _HIGHLIGHT)]
                    if command_id
                    else []
                ),
                record.getMessage(),
                *(
                    f"{self.__paint(key, _HIGHLIGHT)}={_console_value(value)}"
                    for key, value in fields.items()
                    # An event's message is already its name; the short id
                    # stands for `command_id`.
                    if key not in ("event", "command_id")
                    and not (key in hidden and hidden[key] == value)
                ),
            ]
        )
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line

    def __paint(self, text: str, color: str) -> str:
        return f"{color}{text}{_RESET}" if self.colors and color else text


def _console_value(value: object) -> str:
    if isinstance(value, str) and value and " " not in value:
        return value
    return json.dumps(value, default=repr, ensure_ascii=False)


# Marks the handler `setup_logging` added, so a second call replaces it.
_HANDLER_NAME = "dnetcrawl"


def setup_logging(
    output: Literal["console", "json"] = "console",
    level: int | str = logging.INFO,
    levels: Mapping[str, int | str] | None = None,
    stream: IO[str] | None = None,
) -> None:
    """Logs every logger at `level` or above to `stream`, stderr by default.

    `levels` sets individual loggers. The events logger stays at INFO unless
    `levels` names it, so a higher `level` keeps the events. Calling it again
    replaces the handler of the earlier call.
    """
    stream = stream or sys.stderr
    handler = logging.StreamHandler(stream)
    handler.name = _HANDLER_NAME
    handler.addFilter(ContextFilter())
    handler.setFormatter(
        JsonFormatter()
        if output == "json"
        else ConsoleFormatter(colors=stream.isatty())
    )

    root = logging.getLogger()
    for old in [h for h in root.handlers if h.name == _HANDLER_NAME]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    root.setLevel(level)
    for name, logger_level in {
        EVENTS_LOGGER: logging.INFO,
        **(levels or {}),
    }.items():
        logging.getLogger(name).setLevel(logger_level)
    # Also log `warnings.warn`.
    logging.captureWarnings(True)
