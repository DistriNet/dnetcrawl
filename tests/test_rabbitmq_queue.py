"""`RabbitMQQueue`, with stand-ins for pika's callback-based objects."""

import asyncio
from collections.abc import Callable
from typing import Any

import pika
import pytest
from pika.spec import Basic

import dnetcrawl.queues.rabbitmq
from dnetcrawl.queues import Message, QueueClosedError
from dnetcrawl.queues.rabbitmq import MAX_AMQP_PRIORITY, RabbitMQQueue

type Callback = Callable[[Any], None]
type CloseCallback = Callable[[Any, BaseException], None]


class FakeConnection:
    def __init__(self, fail_channel: bool = False) -> None:
        self.is_open = True
        self.is_closing = False
        self.closed_by_client = False
        self.close_callbacks: list[CloseCallback] = []
        self.fail_channel = fail_channel
        self.channels: list[FakeChannel] = []
        self.parameters: pika.connection.Parameters | None = None

    def channel(self, on_open_callback: Callback) -> "FakeChannel":
        """Opens the channel made for this connection, or a new one."""
        channel = self.channels[0] if self.channels else FakeChannel(self)
        loop = asyncio.get_running_loop()
        if self.fail_channel:
            loop.call_soon(channel.broker_close, Exception("access refused"))
        else:
            loop.call_soon(on_open_callback, channel)
        return channel

    def add_on_close_callback(self, callback: CloseCallback) -> None:
        self.close_callbacks.append(callback)

    @property
    def is_closed(self) -> bool:
        return not self.is_open and not self.is_closing

    def lose(self, reason: BaseException) -> None:
        """The connection is lost."""
        self.is_open = self.is_closing = False
        for channel in self.channels:
            if channel.is_open:
                channel.broker_close(reason)
        for callback in self.close_callbacks:
            callback(self, reason)

    def close(self) -> None:
        """Closes like pika: the callbacks run once RabbitMQ confirms."""
        self.closed_by_client = True
        self.is_open, self.is_closing = False, True
        asyncio.get_running_loop().call_soon(
            self.lose, Exception("connection closed by client")
        )


class FakeChannel:
    """Records pika calls; tests decide when the broker "replies"."""

    def __init__(self, connection: FakeConnection | None = None) -> None:
        self.connection = connection or FakeConnection()
        self.connection.channels.append(self)
        self.is_open = True
        self.is_closing = False
        self.calls: list[tuple[str, Any]] = []
        self.replies: list[Callback] = []
        # Set when a transaction call starts waiting for its reply.
        self.replies_changed = asyncio.Event()
        self.close_callbacks: list[CloseCallback] = []
        self.cancel_callbacks: list[Callback] = []
        self.on_message: Callable[..., None] | None = None
        self.publish_error: Exception | None = None

    def add_on_close_callback(self, callback: CloseCallback) -> None:
        self.close_callbacks.append(callback)

    @property
    def is_closed(self) -> bool:
        return not self.is_open and not self.is_closing

    def add_on_cancel_callback(self, callback: Callback) -> None:
        self.cancel_callbacks.append(callback)

    def broker_cancel(self) -> None:
        """The broker cancels the consumer."""
        for callback in self.cancel_callbacks:
            callback(Basic.Cancel())

    def broker_close(self, reason: BaseException) -> None:
        """The broker closes the channel."""
        self.is_open = self.is_closing = False
        for callback in self.close_callbacks:
            callback(self, reason)

    def close(self) -> None:
        """Closes like pika: the callbacks run once RabbitMQ confirms."""
        self.calls.append(("close", None))
        self.is_open, self.is_closing = False, True
        asyncio.get_running_loop().call_soon(
            self.broker_close, Exception("closed by client")
        )

    def basic_qos(self, prefetch_count: int) -> None:
        self.calls.append(("qos", prefetch_count))

    def basic_consume(
        self, queue: str, on_message_callback: Callable[..., None]
    ) -> None:
        self.on_message = on_message_callback

    def deliver(self, body: bytes, tag: int, priority: int = 0) -> None:
        assert self.on_message is not None
        self.on_message(
            self,
            Basic.Deliver(delivery_tag=tag),
            pika.BasicProperties(headers={"h": "v"}, priority=priority),
            body,
        )

    def basic_publish(
        self,
        exchange: str,
        routing_key: str,
        properties: pika.BasicProperties,
        body: bytes,
    ) -> None:
        if self.publish_error is not None:
            raise self.publish_error
        self.calls.append(
            (
                "publish",
                (
                    exchange,
                    routing_key,
                    body,
                    properties.headers,
                    properties.priority,
                    properties.delivery_mode,
                ),
            )
        )

    def basic_ack(self, delivery_tag: int) -> None:
        self.calls.append(("ack", delivery_tag))

    def basic_nack(self, delivery_tag: int, requeue: bool) -> None:
        self.calls.append(("nack", (delivery_tag, requeue)))

    def tx_select(self, callback: Callback) -> None:
        self.calls.append(("tx_select", None))
        self._wait_for_reply(callback)

    def tx_commit(self, callback: Callback) -> None:
        self.calls.append(("tx_commit", None))
        self._wait_for_reply(callback)

    def tx_rollback(self, callback: Callback) -> None:
        self.calls.append(("tx_rollback", None))
        self._wait_for_reply(callback)

    def _wait_for_reply(self, callback: Callback) -> None:
        self.replies.append(callback)
        self.replies_changed.set()

    def reply(self) -> None:
        self.replies.pop(0)(None)

    async def wait_for_calls(self, count: int) -> None:
        """Waits until `count` transaction calls wait for their reply."""
        while len(self.replies) < count:
            self.replies_changed.clear()
            await self.replies_changed.wait()


class AutoReplyChannel(FakeChannel):
    """Replies to transaction calls right away."""

    def _wait_for_reply(self, callback: Callback) -> None:
        callback(None)


def patch_connection(
    monkeypatch: pytest.MonkeyPatch, connection: FakeConnection
) -> None:
    """Makes `RabbitMQQueue.connect` open `connection`."""

    def open_connection(
        parameters: pika.connection.Parameters,
        on_open_callback: Callback,
        on_open_error_callback: Callable[[Any, Any], None],
    ) -> FakeConnection:
        connection.parameters = parameters
        asyncio.get_running_loop().call_soon(on_open_callback, connection)
        return connection

    monkeypatch.setattr(
        dnetcrawl.queues.rabbitmq, "AsyncioConnection", open_connection
    )


async def rabbitmq_queue(
    channel: FakeChannel, prefetch: int = 1
) -> RabbitMQQueue:
    """A queue connected over `channel`."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        patch_connection(monkeypatch, channel.connection)
        return await RabbitMQQueue.connect(
            "amqp://localhost", "commands", exchange="ex", prefetch=prefetch
        )


async def delivered(
    channel: FakeChannel, queue: RabbitMQQueue, tag: int = 1
) -> Message:
    channel.deliver(b"https://example.com", tag, priority=2)
    return await anext(queue)


def tx_calls(channel: FakeChannel) -> list[str]:
    return [c for c, _ in channel.calls if c.startswith("tx_")]


async def test_consumes_one_message_at_a_time() -> None:
    channel = FakeChannel()
    queue = await rabbitmq_queue(channel)

    message = await delivered(channel, queue)

    assert channel.calls == [("qos", 1)]
    assert message.data == b"https://example.com"
    assert message.headers == {"h": "v"}
    assert message.priority == 2


async def test_ack_publishes_and_acks_in_one_transaction() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue, tag=7)
    channel.calls.clear()

    await queue.ack(message, [Message(b"next", {"x-h": "1"}, priority=3)])

    assert channel.calls == [
        ("tx_select", None),
        ("publish", ("ex", "commands", b"next", {"x-h": "1"}, 3, 2)),
        ("ack", 7),
        ("tx_commit", None),
    ]


async def test_transaction_mode_is_selected_once() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    first = await delivered(channel, queue, tag=1)
    await queue.ack(first)
    second = await delivered(channel, queue, tag=2)
    await queue.requeue(second)

    assert tx_calls(channel) == ["tx_select", "tx_commit", "tx_commit"]


async def test_prefetch_sets_qos() -> None:
    channel = FakeChannel()
    await rabbitmq_queue(channel, prefetch=3)

    assert channel.calls == [("qos", 3)]


async def test_requeue_nacks_in_a_transaction() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue, tag=7)
    channel.calls.clear()

    await queue.requeue(message)

    assert channel.calls == [
        ("tx_select", None),
        ("nack", (7, True)),
        ("tx_commit", None),
    ]


@pytest.mark.parametrize("again", ["ack", "requeue"])
async def test_acked_message_cannot_be_acked_again(again: str) -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue)
    await queue.ack(message)
    channel.calls.clear()

    with pytest.raises(ValueError, match="isn't in flight"):
        await getattr(queue, again)(message)

    assert channel.calls == []


async def test_published_priority_is_clamped_to_amqp_range() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    channel.calls.clear()

    await queue.publish(
        [
            Message(b"high", priority=9),
            Message(b"too high", priority=MAX_AMQP_PRIORITY + 1),
            Message(b"low", priority=-1),
        ]
    )

    priorities = [args[4] for call, args in channel.calls if call == "publish"]
    assert priorities == [9, MAX_AMQP_PRIORITY, 0]


async def test_channel_close_fails_waiting_ack() -> None:
    channel = FakeChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue)
    asyncio.get_running_loop().call_soon(
        channel.broker_close, Exception("gone")
    )

    with pytest.raises(QueueClosedError, match="gone"):
        await queue.ack(message)


@pytest.mark.parametrize("lost", ["channel", "connection"])
async def test_lost_channel_or_connection_fails_iteration(lost: str) -> None:
    channel = FakeChannel()
    queue = await rabbitmq_queue(channel)
    close = (
        channel.broker_close if lost == "channel" else channel.connection.lose
    )
    asyncio.get_running_loop().call_soon(close, Exception("gone"))

    with pytest.raises(QueueClosedError, match="gone"):
        await anext(queue)
    await queue.close()  # Nothing left to close.


async def test_cancelled_consumer_ends_iteration_but_keeps_in_flight() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue)
    channel.broker_cancel()

    with pytest.raises(QueueClosedError, match="ConsumerCancelled"):
        await anext(queue)
    await queue.ack(message)
    assert ("ack", 1) in channel.calls


async def test_cancelled_ack_ignores_late_reply() -> None:
    channel = FakeChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue)

    async with asyncio.TaskGroup() as tg:
        ack = tg.create_task(queue.ack(message))
        await channel.wait_for_calls(1)
        channel.reply()  # tx_select
        await channel.wait_for_calls(1)
        ack.cancel()  # While it waits for tx_commit.
        with pytest.raises(asyncio.CancelledError):
            await ack
        channel.reply()  # The late tx_commit; must not raise.

    # The commit was sent, so RabbitMQ applies it; nothing to roll back.
    assert tx_calls(channel) == ["tx_select", "tx_commit"]


async def test_failing_publish_rolls_back_without_ack() -> None:
    channel = AutoReplyChannel()
    channel.publish_error = ValueError("can't encode")
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue, tag=7)

    with pytest.raises(ValueError, match="can't encode"):
        await queue.ack(message, [Message(b"next")])

    assert ("ack", 7) not in channel.calls
    assert tx_calls(channel) == ["tx_select", "tx_rollback"]
    await queue.requeue(message)  # Still in flight.


async def test_ack_on_closed_channel_raises() -> None:
    channel = AutoReplyChannel()
    queue = await rabbitmq_queue(channel)
    message = await delivered(channel, queue)
    channel.broker_close(Exception("gone"))

    with pytest.raises(QueueClosedError):
        await queue.ack(message)


async def test_close_closes_connection_and_ends_iteration() -> None:
    channel = FakeChannel()
    queue = await rabbitmq_queue(channel)

    async with queue:
        pass

    assert channel.connection.closed_by_client
    assert channel.is_closed  # Waited for RabbitMQ to confirm.
    assert await anext(queue, None) is None


async def test_connected_queue_closes_its_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()
    patch_connection(monkeypatch, connection)

    async with await RabbitMQQueue.connect(
        "amqp://user:p%40ss@rabbit:5673/crawl", "commands"
    ) as queue:
        assert queue.queue_name == "commands"

    parameters = connection.parameters
    assert parameters is not None
    assert parameters.host == "rabbit"
    assert parameters.port == 5673
    assert parameters.virtual_host == "crawl"
    credentials = parameters.credentials
    assert isinstance(credentials, pika.PlainCredentials)
    assert (credentials.username, credentials.password) == ("user", "p@ss")
    assert connection.closed_by_client
    assert connection.is_closed
    assert await anext(queue, None) is None


def test_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError, match="connect"):
        RabbitMQQueue()


async def test_connect_closes_connection_if_channel_fails_to_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(fail_channel=True)
    patch_connection(monkeypatch, connection)

    with pytest.raises(QueueClosedError, match="access refused"):
        await RabbitMQQueue.connect("amqp://localhost", "commands")

    assert connection.closed_by_client
    assert connection.is_closed  # Waited for it.
