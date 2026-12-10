"""The queue contract: consume messages, and ack each with what follows.

Delivery is at least once. A message is *in flight* from its delivery until
it is acked or requeued; one that is neither (the worker stopped, or the
connection was lost) is delivered again. Consumers must tolerate duplicates.
"""

import dataclasses
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping, Sequence
from types import TracebackType
from typing import Any, Self


@dataclasses.dataclass(frozen=True, eq=False)
class Message:
    """A message a queue delivered, or one to publish.

    `priority` is a hint, higher goes first. A queue clamps it to the
    priorities it supports, or ignores it if it has none.

    Messages compare by identity: two deliveries of the same data are two
    messages, each acked on its own.
    """

    data: bytes
    headers: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    priority: int = 0


class QueueClosedError(Exception):
    """The queue is closed, or its connection was lost."""


class Queue(AsyncIterator[Message], ABC):
    """Iterate it for messages, publish to it, ack them.

    Iteration ends once the queue is closed, or when an implementation
    documents it. Acking or requeueing a message that isn't in flight on this
    queue raises `ValueError`.
    """

    @abstractmethod
    async def ack(
        self, message: Message, publish: Sequence[Message] = ()
    ) -> None:
        """Publishes `publish`, then acks `message`.

        Once it returns, both happened and are durable. If it raises,
        `message` isn't acked and will be delivered again; what was
        published may stay, unless the queue acks atomically.
        """

    @abstractmethod
    async def requeue(self, message: Message) -> None:
        """Returns `message` to the queue, to be delivered again."""

    @abstractmethod
    async def publish(self, messages: Sequence[Message]) -> None:
        """Publishes `messages`."""

    @abstractmethod
    async def close(self) -> None:
        """Stops consuming; messages still in flight return to the queue."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()
