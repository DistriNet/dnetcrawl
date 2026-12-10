"""Logging helpers for library and plugin code: context fields, events and
event fields.

Fields from `log_context` end up on every line logged inside it, by any
function it calls, and by the tasks and engine threads it starts.
`dnetcrawl.log.formatting` turns them into record fields.

Fields from `add_event_fields` only end up on the events emitted by the code
that opened `collect_event_fields`.
"""

import contextlib
import logging
from collections.abc import Generator, Mapping
from contextvars import ContextVar
from types import MappingProxyType

# Event names and fields are a stable contract; keep this logger at INFO when
# deriving metrics from logs.
EVENTS_LOGGER = "dnetcrawl.events"

# Attributes every `LogRecord` has; fields may not reuse them.
RESERVED_FIELDS = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", None, None))
) | {"message", "asctime"}

# The context outside any `log_context`.
_OUTSIDE: Mapping[str, object] = MappingProxyType({})
# Each value is immutable, so copies of a context can share it.
_context: ContextVar[Mapping[str, object]] = ContextVar(
    "dnetcrawl_log_context", default=_OUTSIDE
)
# Fields by the source that added them.
type EventFields = dict[str, dict[str, object]]

_event_fields: ContextVar[EventFields | None] = ContextVar(
    "dnetcrawl_event_fields", default=None
)

_events = logging.getLogger(EVENTS_LOGGER)


# Also `event`: it marks a line as an event.
_RESERVED = RESERVED_FIELDS | {"event"}


def _check_fields(fields: Mapping[str, object]) -> None:
    if reserved := sorted(_RESERVED.intersection(fields)):
        raise ValueError(f"Reserved log record attributes: {reserved}")


def _context_with(fields: Mapping[str, object]) -> Mapping[str, object]:
    _check_fields(fields)
    return MappingProxyType({**_context.get(), **fields})


@contextlib.contextmanager
def log_context(**fields: object) -> Generator[None]:
    """Adds `fields` to every line logged inside the `with`.

    Nested contexts add to (and may override) the outer ones. Tasks and engine
    threads started inside get a copy: what they add stays theirs.
    """
    token = _context.set(_context_with(fields))
    try:
        yield
    finally:
        _context.reset(token)


def bind_log_context(**fields: object) -> None:
    """Adds `fields` to the enclosing `log_context`, until it ends. Raises
    `RuntimeError` outside one."""
    if _context.get() is _OUTSIDE:
        raise RuntimeError("bind_log_context needs an enclosing log_context")
    _context.set(_context_with(fields))


def get_log_context() -> Mapping[str, object]:
    return _context.get()


def emit_event(
    event: str,
    level: int = logging.INFO,
    /,
    *,
    exc_info: BaseException | bool | None = None,
    **fields: object,
) -> None:
    """Logs `event` with `fields` on the events logger."""
    _check_fields(fields)
    _events.log(
        level,
        event,
        exc_info=exc_info,
        extra={**fields, "event": event},
        stacklevel=2,  # The caller's location, not this function's.
    )


@contextlib.contextmanager
def collect_event_fields() -> Generator[EventFields]:
    """Collects the fields added with `add_event_fields` inside the `with`.
    Tasks and threads started inside add to the same fields."""
    collected: EventFields = {}
    token = _event_fields.set(collected)
    try:
        yield collected
    finally:
        _event_fields.reset(token)


def add_event_fields(source: str, /, **fields: object) -> None:
    """Adds `fields` under `source` to the events of the current
    `collect_event_fields`; does nothing outside one.

    `source` names what adds them, usually a plugin's registered name, so
    fields of different plugins never mix.
    """
    _check_fields({source: None})
    if (collected := _event_fields.get()) is not None:
        collected.setdefault(source, {}).update(fields)


def get_event_fields() -> EventFields:
    """A copy of the event fields added so far; empty outside
    `collect_event_fields`."""
    return dict(_event_fields.get() or {})
