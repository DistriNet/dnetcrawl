import bisect
import dataclasses
import logging
from collections.abc import Sequence

from dnetcrawl.queues.base import Message, Queue

log = logging.getLogger(__name__)


def _by_priority(message: Message) -> int:
    """Sorts `pending` from the highest priority to the lowest."""
    return -message.priority


class LocalQueue(Queue):
    """An in-memory queue, the reference for the `Queue` contract.

    Delivers by priority (any `int`), then in publish order. Acking is
    atomic. Iteration also ends once no message is pending.
    """

    def __init__(self) -> None:
        self.pending: list[Message] = []
        self.in_flight: list[Message] = []
        self.acked: list[Message] = []
        self.requeued: list[Message] = []
        self._closed = False

    async def __anext__(self) -> Message:
        if self._closed:
            raise StopAsyncIteration
        if not self.pending:
            log.debug("Queue drained")
            raise StopAsyncIteration
        message = self.pending.pop(0)
        self.in_flight.append(message)
        return message

    async def ack(
        self, message: Message, publish: Sequence[Message] = ()
    ) -> None:
        self._check_in_flight(message)
        await self.publish(publish)
        self.in_flight.remove(message)
        self.acked.append(message)

    async def requeue(self, message: Message) -> None:
        self._check_in_flight(message)
        self.in_flight.remove(message)
        self._put_back(message)
        self.requeued.append(message)

    async def publish(self, messages: Sequence[Message]) -> None:
        for message in messages:
            # A copy, so each delivery is its own message.
            copy = dataclasses.replace(message)
            # After those with the same priority.
            bisect.insort_right(self.pending, copy, key=_by_priority)
            log.debug(
                "Published message",
                extra={
                    "priority": message.priority,
                    "pending": len(self.pending),
                },
            )

    async def close(self) -> None:
        self._closed = True
        returned = len(self.in_flight)
        while self.in_flight:
            self._put_back(self.in_flight.pop())
        log.debug(
            "Closed queue",
            extra={"returned": returned, "pending": len(self.pending)},
        )

    def _check_in_flight(self, message: Message) -> None:
        if message not in self.in_flight:  # By identity.
            raise ValueError("Message isn't in flight on this queue")

    def _put_back(self, message: Message) -> None:
        """Puts `message` back, before those with the same priority."""
        bisect.insort_left(self.pending, message, key=_by_priority)
