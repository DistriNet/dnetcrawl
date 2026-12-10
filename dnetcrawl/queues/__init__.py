"""Queues that commands are consumed from and published to."""

from dnetcrawl.queues.base import Message, Queue, QueueClosedError

__all__ = [
    "Message",
    "Queue",
    "QueueClosedError",
]
