import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable, Sequence
from typing import Any, Self

from dnetcrawl.utils.extras import MissingExtraError

try:
    import pika
    import pika.connection
    from pika.adapters.asyncio_connection import AsyncioConnection
    from pika.channel import Channel
    from pika.connection import Connection
    from pika.exceptions import ConsumerCancelled
    from pika.spec import Basic
except ImportError as e:
    raise MissingExtraError(__name__, "rabbitmq") from e

from dnetcrawl.queues.base import Message, Queue, QueueClosedError
from dnetcrawl.utils.promise import Promise

log = logging.getLogger(__name__)

# AMQP sends a priority as one byte.
MAX_AMQP_PRIORITY = 255


class RabbitMQQueue(Queue):
    """A RabbitMQ queue, consumed and published to on one channel.

    Publishes go to `exchange`, routed by the queue's name; the default
    exchange (`""`) routes them straight to the queue. Every ack, requeue
    and publish is one AMQP transaction. Priorities are clamped to
    0..`MAX_AMQP_PRIORITY`; RabbitMQ caps them at the queue's
    `x-max-priority`.

    If RabbitMQ closes the channel or cancels the consumer, iteration raises
    `QueueClosedError`.

    Open one with `connect`.
    """

    def __init__(self) -> None:
        raise TypeError("Open a RabbitMQQueue with `RabbitMQQueue.connect`")

    def _consume(
        self, channel: Channel, queue_name: str, exchange: str, prefetch: int
    ) -> None:
        """Consumes `queue_name` on `channel`; closing the queue closes the
        channel's connection."""
        self._channel = channel
        self.queue_name = queue_name
        self.exchange = exchange
        # Received, not yet handed out: delivery tag, properties, body.
        self._deliveries = asyncio.Queue[
            tuple[int, pika.BasicProperties, bytes]
        ]()
        self._in_flight: dict[Message, int] = {}
        # The channel runs one transaction at a time.
        self._transaction_lock = asyncio.Lock()
        self._transactional = False
        # The reply a transaction call waits for.
        self._reply: Promise[None] | None = None
        self._closing = False
        self._closed = asyncio.Event()
        # Why the channel closed, or the consumer was cancelled.
        self._close_reason: BaseException | None = None

        channel.add_on_close_callback(self._on_close)
        channel.add_on_cancel_callback(self._on_cancel)
        channel.basic_qos(prefetch_count=prefetch)
        channel.basic_consume(queue_name, self._on_message)

    @classmethod
    async def connect(
        cls,
        url: str,
        queue_name: str,
        exchange: str = "",
        *,
        prefetch: int = 1,
    ) -> Self:
        """Connects to RabbitMQ at an AMQP URL, e.g.
        `amqp://user:password@host:5672/vhost?heartbeat=30`; percent-encode
        the user, password and vhost. Closing the queue closes the
        connection.

        `prefetch`: unacked messages RabbitMQ sends ahead.
        """
        parameters = pika.URLParameters(url)
        connection = await _open_connection(parameters)
        try:
            channel = await _open_channel(connection)
        except BaseException:
            await _close(connection)
            raise
        log.info(
            "Connected to RabbitMQ",
            extra={
                "host": parameters.host,
                "virtual_host": parameters.virtual_host,
                "queue": queue_name,
                "exchange": exchange,
                "prefetch": prefetch,
            },
        )
        # Skips `__init__`, which refuses direct construction.
        queue = cls.__new__(cls)
        cls._consume(queue, channel, queue_name, exchange, prefetch)
        return queue

    async def __anext__(self) -> Message:
        try:
            delivery_tag, properties, body = await self._deliveries.get()
        except asyncio.QueueShutDown:
            if self._closing:
                raise StopAsyncIteration from None
            raise self._closed_error() from None
        message = Message(
            body, properties.headers or {}, properties.priority or 0
        )
        self._in_flight[message] = delivery_tag
        return message

    async def ack(
        self, message: Message, publish: Sequence[Message] = ()
    ) -> None:
        delivery_tag = self._delivery_tag(message)
        async with self._transaction():
            self._publish(publish)
            self._channel.basic_ack(delivery_tag)
        del self._in_flight[message]

    async def requeue(self, message: Message) -> None:
        delivery_tag = self._delivery_tag(message)
        async with self._transaction():
            self._channel.basic_nack(delivery_tag, requeue=True)
        del self._in_flight[message]

    async def publish(self, messages: Sequence[Message]) -> None:
        async with self._transaction():
            self._publish(messages)

    async def close(self) -> None:
        """Closes the connection, and waits for it.

        RabbitMQ requeues the messages in flight.
        """
        self._closing = True
        self._deliveries.shutdown(immediate=True)
        await _close(self._channel.connection)
        await self._closed.wait()
        log.info("Disconnected from RabbitMQ", extra={"queue": self.queue_name})

    def _on_message(
        self,
        _: Channel,
        method: Basic.Deliver,
        properties: pika.BasicProperties,
        body: bytes,
    ) -> None:
        # Unbounded, but the prefetch limits how many messages arrive.
        self._deliveries.put_nowait(
            (method.delivery_tag or 0, properties, body)
        )

    def _on_close(self, _: Channel, reason: BaseException) -> None:
        """Called once the channel closes, also when its connection does."""
        self._close_reason = reason
        if not self._closing:
            log.error(
                "RabbitMQ closed the channel", extra={"reason": repr(reason)}
            )
        if self._reply is not None:
            self._reply.fail(self._closed_error())
        # RabbitMQ requeues unacked messages, so drop what is buffered.
        self._deliveries.shutdown(immediate=True)
        self._closed.set()

    def _on_cancel(self, _: object) -> None:
        """Called when RabbitMQ cancels the consumer. The channel stays open,
        so messages in flight can still be acked or requeued."""
        self._close_reason = ConsumerCancelled()
        log.error(
            "RabbitMQ cancelled the consumer", extra={"queue": self.queue_name}
        )
        self._deliveries.shutdown(immediate=True)

    def _closed_error(self) -> QueueClosedError:
        reason = self._close_reason
        return QueueClosedError(
            "The queue is closed" + (f": {reason!r}" if reason else "")
        )

    def _delivery_tag(self, message: Message) -> int:
        try:
            return self._in_flight[message]
        except KeyError:
            raise ValueError("Message isn't in flight on this queue") from None

    def _publish(self, messages: Sequence[Message]) -> None:
        for message in messages:
            log.debug(
                "Publishing message",
                extra={
                    "size_bytes": len(message.data),
                    "headers": message.headers,
                    "priority": message.priority,
                },
            )
            self._channel.basic_publish(
                exchange=self.exchange,
                routing_key=self.queue_name,
                body=message.data,
                properties=pika.BasicProperties(
                    headers=message.headers,
                    priority=max(0, min(MAX_AMQP_PRIORITY, message.priority)),
                    delivery_mode=2,  # Persistent.
                ),
            )

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[None]:
        """Commits the channel calls made in its body as one transaction."""
        async with self._transaction_lock:
            if not self._channel.is_open:
                raise self._closed_error()
            if not self._transactional:
                await self._call(self._channel.tx_select)
                self._transactional = True
            try:
                yield
            except BaseException:
                if self._channel.is_open:
                    await self._call(self._channel.tx_rollback)
                    log.debug("Rolled back transaction")
                raise
            await self._call(self._channel.tx_commit)

    async def _call(
        self, method: Callable[[Callable[[Any], None]], None]
    ) -> None:
        """Calls a `tx_*` method, and waits for RabbitMQ's reply."""
        reply = self._reply = Promise[None]()
        try:
            method(lambda _: reply.resolve(None))
            await reply
        finally:
            self._reply = None


def _open_connection(
    parameters: pika.connection.Parameters,
) -> Promise[AsyncioConnection]:
    opened = Promise[AsyncioConnection]()
    AsyncioConnection(
        parameters,
        on_open_callback=opened.resolve,
        on_open_error_callback=lambda _, error: opened.fail(
            Exception(error) if isinstance(error, str) else error
        ),
    )
    return opened


async def _close(closable: Connection | Channel) -> None:
    """Closes `closable` if open, and waits until it is closed."""
    if not closable.is_open:
        return
    closed = Promise[None]()
    closable.add_on_close_callback(lambda _, __: closed.resolve(None))
    closable.close()
    await closed


def _open_channel(connection: AsyncioConnection) -> Promise[Channel]:
    opened = Promise[Channel]()
    channel = connection.channel(on_open_callback=opened.resolve)
    channel.add_on_close_callback(
        lambda _, reason: opened.fail(
            QueueClosedError(f"Channel failed to open: {reason!r}")
        )
    )
    return opened
