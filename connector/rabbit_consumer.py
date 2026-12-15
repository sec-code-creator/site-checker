"""
amqp_consumer.py - a long-lived, resilient AMQP 1.0 consumer (Qpid Proton) with a drop mode.

Use it from another codebase:

    from proton import Message
    from amqp_consumer import AmqpConsumer, ConsumerConfig

    def handle(message: Message) -> None:
        ...  # message.body (bytes for binary payloads), message.properties, ...
             # raise an exception to mark the message as failed

    consumer = AmqpConsumer(ConsumerConfig.from_env(), handle)
    consumer.run()  # blocks until consumer.stop() is called (from a signal or another thread)

Or run it on its own:  python amqp_consumer.py

Behaviour:
  * One long-lived connection and receiver link. Messages stream in continuously;
    it never connects per message.
  * Mutual TLS only: the broker is verified against the CA file (including the
    hostname), and the client authenticates with its certificate and key
    (SASL EXTERNAL). The certificate files are re-read on every reconnect, so
    renewed certificates are picked up without a restart.
  * Settles a message only after the handler returns (accept), so nothing is lost
    if the process dies mid-message (at-least-once; make your handler idempotent).
  * Credit window (prefetch) so a busy queue cannot flood the process's memory.
  * Reconnects forever with exponential backoff and jitter after ANY failure:
    socket drop, TLS/auth failure, broker closing the connection, session or link
    (e.g. queue deleted), connect timeout, or an unexpected exception. The backoff
    resets once a link has stayed open for 10 seconds.
  * Heartbeats (idle timeout) detect a dead broker or half-open socket.
  * A message that cannot be decoded is rejected instead of crashing the loop.
  * Failed messages: rejected (dead-lettered if the broker is set up for it), or with
    AMQP_REQUEUE_ON_ERROR=true, released back to the queue once, then rejected.
  * Graceful shutdown: the message in hand is finished and accepted, prefetched
    messages are released back to the queue, then the connection is closed.
  * systemd: sends READY/STOPPING and watchdog pings when run under a unit with
    Type=notify and WatchdogSec, so a wedged process is restarted automatically.
  * Drop mode (AMQP_DROP_MODE=true): every message is accepted and discarded
    without calling the handler. This permanently deletes the messages.

Dependencies: python-qpid-proton>=0.39 and, optionally, python-dotenv to read a .env file.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import signal
import socket
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from types import FrameType
from typing import Any, Callable, Optional, cast

from proton import Condition, Delivery, Endpoint, Handler as ProtonHandler, Message, SSLDomain
from proton.handlers import IncomingMessageHandler, MessagingHandler
from proton.reactor import Container

__all__ = ["AmqpConsumer", "ConsumerConfig", "Handler"]

log = logging.getLogger(__name__)

# A handler receives the decoded message. Returning normally accepts it;
# raising any Exception rejects (or releases) it.
Handler = Callable[[Message], None]

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

_INITIAL_RECONNECT_DELAY = 1.0  # seconds
_TICK_INTERVAL = 0.5  # seconds between housekeeping checks (stop requests, stats, timeouts)
_STABLE_AFTER = 10.0  # seconds a link must stay open before the reconnect backoff resets
_CLOSE_TIMEOUT = 10.0  # seconds to wait for a clean close before aborting the socket
_FAILURE_MEMORY = 10_000  # recently failed messages remembered for the requeue-once rule


# --------------------------------------------------------------------------- #
# Environment helpers
# --------------------------------------------------------------------------- #
def _env_str(name: str, default: Optional[str] = None) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if default is None:
        raise ValueError(f"Required environment variable {name} is not set")
    return default


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


def _describe(condition: Optional[Condition]) -> str:
    if condition is None:
        return "no reason given"
    if condition.description:
        return f"{condition.name}: {condition.description}"
    return str(condition.name)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ConsumerConfig:
    host: str
    address: str  # the queue's AMQP address; its format depends on the broker
    ca_cert: str  # PEM file of the CA(s) that signed the broker's certificate
    client_cert: str  # PEM file of this client's certificate
    client_key: str  # PEM file of this client's private key (unencrypted)
    port: int = 5671
    sasl_mechanisms: str = "EXTERNAL"
    prefetch: int = 50
    heartbeat: int = 60
    connect_timeout: int = 15
    drop_mode: bool = False
    requeue_on_error: bool = False
    reconnect_max_delay: int = 30
    stats_interval: int = 30
    container_id: str = "amqp-consumer"

    def __post_init__(self) -> None:
        for label, path in (
            ("CA certificate", self.ca_cert),
            ("client certificate", self.client_cert),
            ("client key", self.client_key),
        ):
            if not os.path.isfile(path):
                raise ValueError(f"{label} file not found: {path}")
            if not os.access(path, os.R_OK):
                raise ValueError(f"{label} file is not readable by this user: {path}")
        if self.prefetch < 1:
            raise ValueError("prefetch must be >= 1")
        if self.connect_timeout < 1:
            raise ValueError("connect_timeout must be >= 1")
        if self.reconnect_max_delay < 1:
            raise ValueError("reconnect_max_delay must be >= 1")

    @classmethod
    def from_env(cls, env_file: Optional[str] = None) -> "ConsumerConfig":
        """Build the config from environment variables.

        If python-dotenv is installed, a .env file is loaded first: env_file if
        given, otherwise the nearest .env found from the current working
        directory upwards. Variables already set in the environment win.
        """
        try:
            from dotenv import find_dotenv, load_dotenv
        except ImportError:
            if env_file is not None:
                raise RuntimeError("python-dotenv is required to load env_file") from None
        else:
            load_dotenv(env_file or find_dotenv(usecwd=True))

        return cls(
            host=_env_str("AMQP_HOST"),
            port=_env_int("AMQP_PORT", 5671, minimum=1),
            address=_env_str("AMQP_ADDRESS"),
            ca_cert=_env_str("AMQP_CA_CERT"),
            client_cert=_env_str("AMQP_CLIENT_CERT"),
            client_key=_env_str("AMQP_CLIENT_KEY"),
            sasl_mechanisms=_env_str("AMQP_SASL_MECHANISMS", "EXTERNAL"),
            prefetch=_env_int("AMQP_PREFETCH", 50, minimum=1),
            heartbeat=_env_int("AMQP_HEARTBEAT", 60, minimum=0),
            connect_timeout=_env_int("AMQP_CONNECT_TIMEOUT", 15, minimum=1),
            drop_mode=_env_bool("AMQP_DROP_MODE", False),
            requeue_on_error=_env_bool("AMQP_REQUEUE_ON_ERROR", False),
            reconnect_max_delay=_env_int("AMQP_RECONNECT_MAX_DELAY", 30, minimum=1),
            stats_interval=_env_int("AMQP_STATS_INTERVAL", 30, minimum=0),
            container_id=_env_str("AMQP_CONTAINER_ID", "amqp-consumer"),
        )

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host  # IPv6 literal
        return f"amqps://{host}:{self.port}"

    def ssl_domain(self) -> SSLDomain:
        """Build a fresh TLS context; called on every connect so renewed certs are used."""
        domain = SSLDomain(SSLDomain.MODE_CLIENT)
        domain.set_trusted_ca_db(self.ca_cert)
        domain.set_peer_authentication(SSLDomain.VERIFY_PEER_NAME, self.ca_cert)
        domain.set_credentials(self.client_cert, self.client_key, None)
        return domain


def _stable(value: Any) -> Any:
    """A form of value whose repr depends only on its content."""
    if isinstance(value, (memoryview, bytearray)):
        return bytes(value)
    if isinstance(value, dict):
        return tuple(sorted(((repr(_stable(k)), _stable(v)) for k, v in value.items()), key=repr))
    if isinstance(value, (list, tuple)):
        return tuple(_stable(v) for v in value)
    return value


class _FailureTracker:
    """Counts recent handler failures per message.

    The AMQP delivery-count header is meant to say how often a message was tried,
    but some brokers never increase it when a message is released. Without this,
    a message that always fails could be requeued forever.
    """

    def __init__(self, size: int = _FAILURE_MEMORY) -> None:
        self._size = size
        self._counts: OrderedDict[str, int] = OrderedDict()

    @staticmethod
    def key(message: Message) -> str:
        if message.id is not None:
            return f"id:{message.id!r}"
        # No message id: identify it by its body and application properties. Annotations
        # are left out because some brokers change them on every redelivery.
        content = repr((_stable(message.body), _stable(message.properties))).encode()
        return "hash:" + hashlib.blake2b(content, digest_size=16).hexdigest()

    def record(self, message: Message) -> int:
        """Record a failure and return how many times this message has now failed."""
        key = self.key(message)
        count = self._counts.pop(key, 0) + 1
        self._counts[key] = count
        if len(self._counts) > self._size:
            self._counts.popitem(last=False)  # forget the oldest
        return count


# --------------------------------------------------------------------------- #
# systemd notify (no-op unless run by systemd with NOTIFY_SOCKET set)
# --------------------------------------------------------------------------- #
def _sd_notify(state: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]  # abstract namespace socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(state.encode())
    except OSError:
        log.debug("sd_notify(%s) failed", state, exc_info=True)


def _watchdog_interval() -> Optional[float]:
    """Seconds between watchdog pings (a quarter of WatchdogSec), or None if off."""
    raw = os.environ.get("WATCHDOG_USEC", "").strip()
    if not raw or not os.environ.get("NOTIFY_SOCKET"):
        return None
    try:
        return max(int(raw) / 1_000_000 / 4, 0.5)
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Consumer
# --------------------------------------------------------------------------- #
class AmqpConsumer:
    """Consumes one AMQP 1.0 address until stop() is called, reconnecting forever.

    run() and every Proton call happen on the thread that calls run(); stop() is
    safe to call from any thread or from a signal handler.
    """

    def __init__(self, config: ConsumerConfig, handler: Optional[Handler] = None) -> None:
        if handler is None and not config.drop_mode:
            raise ValueError("A handler is required unless drop mode is enabled")
        self.config = config
        self.handler = handler
        self._stop_event = threading.Event()
        self._reconnect_delay = _INITIAL_RECONNECT_DELAY
        self._last_stats = time.monotonic()
        self._watchdog_every = _watchdog_interval()
        self._last_watchdog = 0.0
        self.failures = _FailureTracker()
        self.processed = 0
        self.dropped = 0
        self.failed = 0

    def stop(self) -> None:
        """Ask the consumer to finish the current message, close cleanly and exit run()."""
        self._stop_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    def run(self) -> None:
        """Consume until stop() is called. Never raises on broker or network failures."""
        cfg = self.config
        if cfg.drop_mode:
            log.warning(
                "DROP MODE is ON: every message on %r will be accepted and discarded",
                cfg.address,
            )
        self._stop_event.clear()
        self._last_stats = time.monotonic()
        _sd_notify("READY=1")

        while not self._stop_event.is_set():
            self.watchdog_ping()
            session = _Session(self)
            try:
                Container(session, container_id=cfg.container_id).run()
            except Exception:
                log.exception("Unexpected error in the consumer event loop")
            if self._stop_event.is_set():
                break
            delay = self._next_delay()
            log.warning("Disconnected; reconnecting in %.1fs", delay)
            self._sleep(delay)

        _sd_notify("STOPPING=1")
        self.log_stats()
        log.info("Consumer stopped")

    # ------------------------------------------------------------------ #
    # Used by _Session
    # ------------------------------------------------------------------ #
    def reset_backoff(self) -> None:
        self._reconnect_delay = _INITIAL_RECONNECT_DELAY

    def watchdog_ping(self) -> None:
        if self._watchdog_every is None:
            return
        now = time.monotonic()
        if now - self._last_watchdog >= self._watchdog_every:
            self._last_watchdog = now
            _sd_notify("WATCHDOG=1")

    def maybe_log_stats(self) -> None:
        interval = self.config.stats_interval
        if interval and time.monotonic() - self._last_stats >= interval:
            self.log_stats()

    def log_stats(self) -> None:
        self._last_stats = time.monotonic()
        log.info(
            "Stats: processed=%d dropped=%d failed=%d",
            self.processed,
            self.dropped,
            self.failed,
        )

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _next_delay(self) -> float:
        delay = self._reconnect_delay
        self._reconnect_delay = min(delay * 2, float(self.config.reconnect_max_delay))
        return delay * random.uniform(0.5, 1.0)  # jitter so many consumers don't stampede

    def _sleep(self, seconds: float) -> None:
        """Wait for the reconnect delay, waking early on stop() and keeping the watchdog fed."""
        deadline = time.monotonic() + seconds
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.watchdog_ping()
            self._stop_event.wait(min(remaining, 1.0))


class _Timer(ProtonHandler):
    """Adapts a plain callback to Proton's timer-task handler interface."""

    def __init__(self, callback: Callable[[], None]) -> None:
        super().__init__()
        self._callback = callback

    def on_timer_task(self, event: Any) -> None:
        self._callback()


class _Session(MessagingHandler):
    """One connection attempt: connect, consume until anything fails or stop is asked, close.

    Proton's own reconnect is disabled; when this session ends for any reason,
    the Container's run() returns and AmqpConsumer.run() starts a new one after a
    backoff. That way every kind of failure takes the same, well-tested path.
    """

    def __init__(self, consumer: AmqpConsumer) -> None:
        super().__init__(
            prefetch=consumer.config.prefetch,
            auto_accept=False,
            peer_close_is_error=True,  # a broker-initiated close is never silently ignored
        )
        # Deliveries are handled by on_delivery below, so that a message which
        # cannot be decoded is rejected rather than crashing the event loop.
        self.handlers = [
            h
            for h in cast("list[Any]", self.handlers)
            if not isinstance(h, IncomingMessageHandler)
        ]
        self._consumer = consumer
        self._cfg = consumer.config
        self._container: Optional[Container] = None
        self._connection: Any = None
        self._receiver: Any = None
        self._tick_task: Any = None
        self._abort_task: Any = None
        self._started_at = time.monotonic()
        self._link_open_since: Optional[float] = None
        self._stable = False
        self._closing = False
        self._finished = False

    # ----------------------------- lifecycle ---------------------------- #
    def on_start(self, event: Any) -> None:
        cfg = self._cfg
        self._container = event.container
        log.info("Connecting to %s, address %r", cfg.url, cfg.address)
        self._connection = event.container.connect(
            url=cfg.url,
            ssl_domain=cfg.ssl_domain(),
            sasl_enabled=True,
            allowed_mechs=cfg.sasl_mechanisms,
            heartbeat=cfg.heartbeat or None,
            reconnect=False,
        )
        self._receiver = event.container.create_receiver(self._connection, cfg.address)
        self._schedule_tick()

    def on_link_opened(self, event: Any) -> None:
        # Our receiver is the only link. (Proton gives each event a new wrapper
        # object, so an identity check against self._receiver would never match.)
        if event.link.is_receiver:
            self._link_open_since = time.monotonic()
            log.info("Consuming from %r (prefetch=%d)", self._cfg.address, self._cfg.prefetch)

    def on_transport_closed(self, event: Any) -> None:
        # Always the last event of a session, whatever caused it.
        if not self._closing:
            log.error("Connection lost: %s", _describe(event.transport.condition))
        self._finish()

    # ------------------------------ errors ------------------------------ #
    def on_transport_error(self, event: Any) -> None:
        log.error("Transport error: %s", _describe(event.transport.condition))

    def on_connection_error(self, event: Any) -> None:
        log.error("Broker closed the connection: %s", _describe(event.connection.remote_condition))
        self._close()

    def on_session_error(self, event: Any) -> None:
        log.error("Broker closed the session: %s", _describe(event.session.remote_condition))
        self._close()

    def on_link_error(self, event: Any) -> None:
        log.error(
            "Broker closed the receiver on %r: %s",
            self._cfg.address,
            _describe(event.link.remote_condition),
        )
        self._close()

    # ----------------------------- messages ----------------------------- #
    def on_delivery(self, event: Any) -> None:
        delivery = event.delivery
        link = delivery.link
        if not link.is_receiver:
            return
        if delivery.aborted:
            delivery.settle()
            return
        if not delivery.readable or delivery.partial:
            return  # wait for the rest of a large message

        if self._closing or link.state & Endpoint.LOCAL_CLOSED:
            self.release(delivery, delivered=False)  # shutting down: back to the queue untouched
            return

        message = Message()
        try:
            message.decode(link.recv(delivery.pending))
        except Exception:
            log.exception("Received a message that cannot be decoded; rejecting it")
            link.advance()
            self.reject(delivery)
            self._consumer.failed += 1
            return
        link.advance()
        if isinstance(message.body, memoryview):
            message.body = bytes(message.body)  # a view into Proton's buffer; copy it out
        self._process(message, delivery)

    def _process(self, message: Message, delivery: Delivery) -> None:
        consumer = self._consumer

        if self._cfg.drop_mode:
            self.accept(delivery)
            consumer.dropped += 1
            return

        assert consumer.handler is not None  # guaranteed by AmqpConsumer.__init__
        try:
            consumer.handler(message)
        except Exception:
            # Earlier failed attempts: the broker's delivery-count or our own count, whichever is higher.
            attempts = message.delivery_count or 0
            if self._cfg.requeue_on_error:
                attempts = max(attempts, consumer.failures.record(message) - 1)
            requeue = self._cfg.requeue_on_error and attempts == 0
            log.exception(
                "Handler failed (message id=%r, earlier attempts=%d); %s",
                message.id,
                attempts,
                "releasing it back to the queue" if requeue else "rejecting it",
            )
            if requeue:
                # Plain RELEASED: every broker and Proton version treats it as "back on the
                # queue". Retries are counted by self._consumer.failures, not by the broker.
                self.release(delivery, delivered=False)
            else:
                self.reject(delivery)
            consumer.failed += 1
        else:
            self.accept(delivery)
            consumer.processed += 1

    # --------------------------- housekeeping --------------------------- #
    def _schedule_tick(self) -> None:
        if self._container is not None and not self._finished:
            self._tick_task = self._container.schedule(_TICK_INTERVAL, _Timer(self._tick))

    def _tick(self) -> None:
        self._tick_task = None
        if self._finished:
            return
        consumer = self._consumer
        now = time.monotonic()
        consumer.watchdog_ping()

        if consumer.stopping and not self._closing:
            if self._connection is not None and self._connection.state & Endpoint.REMOTE_ACTIVE:
                log.info("Stopping: closing the receiver and connection")
                self._close()
            else:  # still connecting: nothing to close cleanly
                log.info("Stopping: abandoning the connection attempt")
                self._closing = True
                self._abort()
        elif (
            self._link_open_since is None
            and not self._closing
            and now - self._started_at >= self._cfg.connect_timeout
        ):
            log.error(
                "No connection to %s within %ds; giving up on this attempt",
                self._cfg.url,
                self._cfg.connect_timeout,
            )
            self._closing = True
            self._abort()

        if not self._stable and self._link_open_since is not None:
            if now - self._link_open_since >= _STABLE_AFTER:
                self._stable = True
                consumer.reset_backoff()

        consumer.maybe_log_stats()
        self._schedule_tick()

    def _close(self) -> None:
        """Start a clean close; abort the socket if it has not finished in time."""
        if self._closing or self._container is None:
            return
        self._closing = True
        if self._receiver is not None and self._receiver.state & Endpoint.LOCAL_ACTIVE:
            self._receiver.close()
        if self._connection is not None and self._connection.state & Endpoint.LOCAL_ACTIVE:
            self._connection.close()
        self._abort_task = self._container.schedule(_CLOSE_TIMEOUT, _Timer(self._abort_after_timeout))

    def _abort_after_timeout(self) -> None:
        self._abort_task = None
        if not self._finished:
            log.warning("Connection did not close within %.0fs; aborting it", _CLOSE_TIMEOUT)
            self._abort()

    def _abort(self) -> None:
        """Close the socket immediately; on_transport_closed then ends the session."""
        transport = self._connection.transport if self._connection is not None else None
        if transport is not None:
            transport.close_tail()
            transport.close_head()
        else:
            self._finish()
            if self._container is not None:
                self._container.stop()

    def _finish(self) -> None:
        """Cancel our timers so the Container has nothing left to do and run() returns."""
        self._finished = True
        for task in (self._tick_task, self._abort_task):
            if task is not None:
                task.cancel()
        self._tick_task = None
        self._abort_task = None


# --------------------------------------------------------------------------- #
# Standalone entry point
# --------------------------------------------------------------------------- #
def _example_handler(message: Message) -> None:
    """Replace this with your own processing."""
    log.debug("Received message id=%r", message.id)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Proton logs every reconnect step itself; our own log lines report each one.
    logging.getLogger("proton").setLevel(logging.WARNING)

    consumer = AmqpConsumer(ConsumerConfig.from_env(), _example_handler)

    def _shutdown(signum: int, frame: Optional[FrameType]) -> None:
        log.info("Received %s, shutting down", signal.Signals(signum).name)
        consumer.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    consumer.run()


if __name__ == "__main__":
    main()
