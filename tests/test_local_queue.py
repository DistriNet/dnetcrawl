"""`LocalQueue`, the reference for the `Queue` contract."""

import pytest

from dnetcrawl.queues import Message
from dnetcrawl.queues.local import LocalQueue


async def queue_with(*messages: Message) -> LocalQueue:
    queue = LocalQueue()
    await queue.publish(messages)
    return queue


def data(messages: list[Message]) -> list[bytes]:
    return [m.data for m in messages]


async def test_delivers_by_priority_then_in_publish_order() -> None:
    queue = await queue_with(
        Message(b"a"),
        Message(b"b", priority=2),
        Message(b"c"),
        Message(b"d", priority=2),
    )

    assert [m.data async for m in queue] == [b"b", b"d", b"a", b"c"]


async def test_iteration_ends_once_empty() -> None:
    queue = LocalQueue()

    assert await anext(queue, None) is None


async def test_ack_publishes_and_acks() -> None:
    queue = await queue_with(Message(b"a"))
    message = await anext(queue)

    await queue.ack(message, [Message(b"b"), Message(b"c")])

    assert queue.acked == [message]
    assert queue.in_flight == []
    assert data(queue.pending) == [b"b", b"c"]


async def test_each_delivery_is_its_own_message() -> None:
    seed = Message(b"a")
    queue = await queue_with(seed, seed)
    first = await anext(queue)
    second = await anext(queue)

    await queue.ack(first, [first])  # Back to the end of the queue.
    await queue.ack(second)

    assert queue.acked == [first, second]
    assert data(queue.pending) == [b"a"]
    assert queue.pending[0] is not first


@pytest.mark.parametrize("again", ["ack", "requeue"])
async def test_acked_message_cannot_be_acked_again(again: str) -> None:
    queue = await queue_with(Message(b"a"))
    message = await anext(queue)
    await queue.ack(message)

    with pytest.raises(ValueError, match="isn't in flight"):
        await getattr(queue, again)(message)

    assert queue.acked == [message]
    assert queue.requeued == []


async def test_message_of_another_queue_cannot_be_acked() -> None:
    other = await queue_with(Message(b"a"))
    message = await anext(other)

    queue = LocalQueue()

    with pytest.raises(ValueError, match="isn't in flight"):
        await queue.ack(message, [Message(b"b")])

    assert queue.pending == []  # Nothing published.


async def test_requeue_returns_message_first_among_its_priority() -> None:
    queue = await queue_with(
        Message(b"a", priority=1),
        Message(b"b", priority=1),
        Message(b"c"),
    )
    message = await anext(queue)

    await queue.requeue(message)

    assert queue.requeued == [message]
    assert data(queue.pending) == [b"a", b"b", b"c"]


async def test_close_returns_messages_in_flight_and_ends_iteration() -> None:
    queue = await queue_with(Message(b"a"), Message(b"b"))
    async with queue:
        await anext(queue)
        await anext(queue)

    assert data(queue.pending) == [b"a", b"b"]
    assert queue.in_flight == []
    assert await anext(queue, None) is None
