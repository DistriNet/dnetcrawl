import dataclasses
import logging
import time
from collections.abc import Callable
from typing import Any

from dnetcrawl.command import Command
from dnetcrawl.engines.base import engine_registry
from dnetcrawl.generators.base import (
    generator_registry,
    seed_generator_registry,
)
from dnetcrawl.log.context import (
    bind_log_context,
    collect_event_fields,
    log_context,
)
from dnetcrawl.queues.base import Message, Queue, QueueClosedError
from dnetcrawl.registry import RawConfig, Registry
from dnetcrawl.stores.base import Record, Store
from dnetcrawl.utils.parsing import ParseError, parse
from dnetcrawl.worker import events
from dnetcrawl.worker.config import WorkerConfig
from dnetcrawl.worker.engine_runner import (
    EngineRunner,
    EngineStartError,
    EngineStuckError,
)
from dnetcrawl.worker.engine_thread import EngineThread
from dnetcrawl.worker.entry_format import entry_format_registry
from dnetcrawl.worker.message_format import (
    UnreadableMessageError,
    command_from_message,
    command_to_message,
)

log = logging.getLogger(__name__)


class GeneratorError(Exception):
    """A generator failed, or couldn't be created."""


def unwrap_exception_group(error: Exception) -> Exception:
    """The only exception inside (nested) single-exception groups.

    Engines' task groups wrap errors in these, which only hides them in logs.
    """
    if isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
        return unwrap_exception_group(error.exceptions[0])
    return error


class Worker:
    def __init__(
        self,
        config: WorkerConfig,
        queue: Queue,
        store: Store | None = None,
    ):
        self.config = config
        self.queue = queue
        self.store = store
        # Fails early for an unknown name.
        self.entry_format = entry_format_registry.create(config.entry_format)
        # How engines run apart from the worker.
        self.engine_runner: type[EngineRunner] = EngineThread
        log.info(
            "Worker created",
            extra={
                "config": dataclasses.asdict(config),
                "queue": type(queue).__name__,
                "store": type(store).__name__ if store else None,
            },
        )

    async def process_next(self) -> bool:
        message = await anext(self.queue, None)
        if message is None:
            return False

        await self._process(message)
        return True

    async def run(self) -> None:
        async for message in self.queue:
            await self._process(message)

    async def _process(self, message: Message) -> None:
        """Acks `message` with the commands that follow from it, or
        requeues it when the worker failed."""
        # Filled in by `_handle` and plugins.
        with log_context(), collect_event_fields():
            try:
                new_commands, error = await self._handle(message)
                await self.queue.ack(
                    message, [command_to_message(c) for c in new_commands]
                )
                log.debug(
                    "Acked message", extra={"published": len(new_commands)}
                )
            except Exception as e:
                # Likely not the command's fault, so it doesn't count as an
                # attempt. The worker stops instead of failing every message.
                events.worker_failed(e)
                # A closed queue returns its messages in flight by itself.
                if not isinstance(e, QueueClosedError):
                    await self.queue.requeue(message)
                    log.debug("Requeued message")
                raise
            if isinstance(error, EngineStuckError):
                # Continuing would leak a thread and possibly a browser.
                raise error

    async def _handle(
        self, message: Message
    ) -> tuple[list[Command], Exception | None]:
        """The commands that follow from `message`, and its command's error.

        Only the engine run can fail the command. Any other error, including
        `UnreadableMessageError`, is raised as a worker failure.
        """
        command = command_from_message(message, self.entry_format)
        bind_log_context(**events.command_fields(command))
        config = self._config(command)
        bind_log_context(engine=config.engine)

        if command.generator is None:
            seeded = self._generate(
                seed_generator_registry,
                config.seed_generators,
                lambda generator: generator.generate(command),
            )
            if commands := [cmd for cmds in seeded.values() for cmd in cmds]:
                events.command_seeded(seeded)
                return commands, None

        engine = engine_registry.create(config.engine, config.engine_config)
        try:
            run = await self.engine_runner(engine).run(
                command.entry, config.engine_timeout
            )
        except EngineStartError:
            raise  # A worker failure, not the command's.
        except Exception as e:
            error = unwrap_exception_group(e)
            retry = await self._retry_or_give_up(command, config, error)
            events.engine_finished(engine, error=error)
            events.attempt_failed(
                command, error, bool(retry), config.max_attempts
            )
            return retry, error

        generated = self._generate(
            generator_registry,
            config.generators,
            lambda generator: generator.generate(command, run.result),
        )
        await self._store(Record(command, run.result))
        events.engine_finished(
            engine, stop_error=run.stop_error, generated=generated
        )

        return [cmd for cmds in generated.values() for cmd in cmds], None

    def _config(self, command: Command) -> WorkerConfig:
        """The config to handle `command` with: its own if allowed, or the
        worker's. Registries ensure an (untrusted) command config only names
        registered plugins."""
        if command.config is None:
            return self.config
        if not self.config.allow_command_config:
            raise UnreadableMessageError(
                "Command has a config of its own, which this worker doesn't "
                f"allow (see `allow_command_config`): {command.config}"
            )
        log.debug(
            "Using the command's config", extra={"config": command.config}
        )
        # TODO: merge with the worker's config.
        try:
            return parse(command.config, WorkerConfig)
        except ParseError as e:
            raise UnreadableMessageError(
                f"Invalid config of command: {command.config}"
            ) from e

    def _generate[G](
        self,
        registry: Registry[G, Any],
        configs: dict[str, RawConfig],
        generate: Callable[[G], list[Command]],
    ) -> dict[str, list[Command]]:
        """The commands each of `configs`' generators makes, by name."""
        generated: dict[str, list[Command]] = {}
        for name, options in configs.items():
            try:
                generated[name] = generate(registry.create(name, options))
            except Exception as e:
                raise GeneratorError(
                    f"The {registry.kind} '{name}' failed"
                ) from e
        return generated

    async def _retry_or_give_up(
        self, command: Command, config: WorkerConfig, error: Exception
    ) -> list[Command]:
        """The command again, or nothing after its last attempt."""
        command.failed_attempts += 1
        if command.failed_attempts < config.max_attempts:
            return [command]
        await self._store(Record(command, None, repr(error)))
        return []

    async def _store(self, record: Record) -> None:
        if self.store is None:
            return
        started = time.monotonic()
        await self.store.store(record)
        log.debug(
            "Stored result",
            extra={"duration_ms": round((time.monotonic() - started) * 1000)},
        )
