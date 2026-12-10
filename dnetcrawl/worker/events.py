"""The worker's events (see "Events" in the README).

Their names and fields are a public contract.
"""

import logging
import time
from typing import Any

from dnetcrawl.command import Command
from dnetcrawl.engines.base import PageError
from dnetcrawl.log.context import emit_event, get_event_fields
from dnetcrawl.resource import Resource
from dnetcrawl.worker.engine_runner import EngineStuckError


def command_fields(command: Command) -> dict[str, object]:
    """Log context fields for `command`."""
    return {
        "command_id": command.id,
        "seed_id": command.seed_id,
        "parent_id": command.parent_id,
        "depth": command.depth,
        "attempt": command.failed_attempts + 1,
        "generator": command.generator,
        "url": command.entry.content,
    }


def _error_fields(error: BaseException) -> dict[str, str]:
    return {"type": type(error).__name__, "message": str(error)}


def _with_event_fields(**fields: object) -> dict[str, Any]:
    """`fields` merged over the event fields added by plugins."""
    return {**get_event_fields(), **fields}


def _counts(generated: dict[str, list[Command]]) -> dict[str, int]:
    return {name: len(commands) for name, commands in generated.items()}


def engine_finished(
    engine: Resource,
    error: Exception | None = None,
    stop_error: Exception | None = None,
    generated: dict[str, list[Command]] | None = None,
) -> None:
    """Emits `engine.finished`.

    `error` failed the run; `stop_error` failed stopping the engine after a
    run that kept its result.
    """
    now = time.monotonic()
    started = next(iter(engine.lifecycle.values()), now)
    fields: dict[str, Any] = {"duration_ms": round((now - started) * 1000)}
    if generated is not None:
        fields["generated"] = _counts(generated)
    if error is not None:
        fields["error"] = _error_fields(error)
    if stop_error is not None:
        fields["stop_error"] = _error_fields(stop_error)
    failure = error if error is not None else stop_error
    if failure is not None:
        # Which resource hung or failed, and what it was doing.
        fields["resources"] = engine.lifecycle_tree()
    emit_event(
        "engine.finished",
        logging.INFO if failure is None else logging.WARNING,
        # These tracebacks only show where the failure was noticed.
        exc_info=(
            None
            if isinstance(failure, TimeoutError | EngineStuckError | PageError)
            else failure
        ),
        **_with_event_fields(**fields),
    )


def attempt_failed(
    command: Command, error: Exception, retried: bool, max_attempts: int
) -> None:
    """Emits `command.retried`, or `command.failed` after the last attempt."""
    if retried:
        emit_event(
            "command.retried",
            next_attempt=command.failed_attempts + 1,
            max_attempts=max_attempts,
        )
    else:
        emit_event(
            "command.failed",
            logging.ERROR,
            attempts=command.failed_attempts,
            error=_error_fields(error),
        )


def command_seeded(generated: dict[str, list[Command]]) -> None:
    emit_event(
        "command.seeded", **_with_event_fields(generated=_counts(generated))
    )


def worker_failed(error: Exception) -> None:
    # Includes the event fields added before the failure.
    emit_event(
        "worker.failed",
        logging.ERROR,
        exc_info=error,
        **_with_event_fields(error=_error_fields(error)),
    )
