"""
rabbit_consumer.py - a robust RabbitMQ queue consumer.

Use it from another codebase:

    from rabbit_consumer import ConsumerConfig, RabbitConsumer

    def handle(body: bytes, properties, method) -> None:
        ...  # your processing; raise an exception to mark the message as failed,
             # or TemporaryError to put it back on the queue and retry after a pause

    consumer = RabbitConsumer(ConsumerConfig.from_env(), handle)
    consumer.run()  # blocks until consumer.stop() is called (from a signal or another thread)

Or run it on its own:  python rabbit_consumer.py
When run on its own, every message is saved to a daily file in MESSAGE_DIR
(see save_message_to_file); this is a stand-in until messages go to a database.

Behaviour:
  * Manual acks: a message is acked only after the handler returns without error,
    so nothing is lost if the process dies mid-message (at-least-once delivery;
    make your handler idempotent).
  * Prefetch limit, so a busy queue cannot flood the process's memory.
  * Automatic reconnect with exponential backoff and jitter after any connection
    or channel failure; the backoff resets once consuming resumes.
  * Poison-message protection: a failed message is requeued at most once
    (if RABBITMQ_REQUEUE_ON_ERROR=true), then rejected, which sends it to the
    queue's dead-letter exchange if one is configured, otherwise discards it.
  * Graceful shutdown: the message in hand is finished and acked, prefetched
    messages are returned to the queue, then the connection is closed.
  * Temporary failures: a handler that raises TemporaryError (e.g. disk full,
    database down) puts the message back on the queue, and the consumer pauses
    and reconnects with backoff, so no message is lost to an outage.
  * TLS only: every connection uses TLS 1.2 or newer, presents the client
    certificate, verifies the broker's certificate and hostname against the CA
    file, then logs in with the username and password. There is no plain mode.

Configuration is read from the .env file at ENV_FILE (below). Variables already
set in the real environment take priority over the file.

When run on its own, logs go to the console (journald under systemd) and to the
rotating log file at LOG_FILE. See rabbit-consumer.service to run it as a service.

Dependencies: pika>=1.3,<2 (BlockingConnection is removed in pika 2.0) and python-dotenv.
"""

from __future__ import annotations

import base64
import json
import logging
import logging.handlers
import os
import random
import signal
import ssl
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import FrameType
from typing import Any, Callable, Optional

import pika
from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import Basic, BasicProperties

__all__ = ["ConsumerConfig", "Handler", "RabbitConsumer", "TemporaryError"]

# --------------------------------------------------------------------------- #
# File locations: change these to suit your host
# --------------------------------------------------------------------------- #
# The .env file to load. Only this file is read; there is no search for one.
ENV_FILE = "/opt/rabbit-consumer/.env"

# Log file used when running standalone. The directory must exist and be writable
# (the systemd unit creates /var/log/rabbit-consumer). Set to None for console only.
LOG_FILE: Optional[str] = "/var/log/rabbit-consumer/rabbit-consumer.log"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024  # rotate at 10 MB
LOG_FILE_BACKUP_COUNT = 5  # keep this many rotated files

# Where save_message_to_file writes messages: one file per day (UTC),
# messages-YYYY-MM-DD.jsonl. The systemd unit creates /var/lib/rabbit-consumer.
# TODO: remove once messages are written to the database instead.
MESSAGE_DIR = "/var/lib/rabbit-consumer/messages"

log = logging.getLogger(__name__)

# A handler receives the raw body, the message properties and the delivery info.
# Returning normally acks the message; raising TemporaryError requeues it and pauses
# the consumer; raising any other Exception rejects it (see RABBITMQ_REQUEUE_ON_ERROR).
Handler = Callable[[bytes, BasicProperties, Basic.Deliver], None]


class TemporaryError(Exception):
    """Raise from a handler when the failure is not the message's fault (disk full,
    database unreachable): the message goes back on the queue and the consumer
    reconnects after a backoff, instead of rejecting the message."""

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

_INITIAL_RECONNECT_DELAY = 1.0  # seconds
_POLL_INTERVAL = 1.0  # seconds between checks for a stop request when the queue is idle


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


def _load_env_file(path: str) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        raise RuntimeError("python-dotenv is required to load the .env file") from None
    if not os.path.isfile(path):
        raise FileNotFoundError(f".env file not found at {path} (set ENV_FILE in rabbit_consumer.py)")
    load_dotenv(path, override=False)
    log.info("Loaded configuration from %s", path)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ConsumerConfig:
    queue: str
    host: str
    username: str
    password: str = field(repr=False)  # never printed in logs
    ca_file: str  # CA that signed the broker's certificate
    cert_file: str  # client certificate (or a combined cert + key .pem)
    key_file: Optional[str] = None  # client private key; None if it is inside cert_file
    key_password: Optional[str] = field(default=None, repr=False)  # if the key is encrypted
    port: int = 5671
    vhost: str = "/"
    prefetch_count: int = 50
    heartbeat: int = 60
    requeue_on_error: bool = False
    reconnect_max_delay: int = 30
    stats_interval: int = 30
    connection_name: str = "rabbit-consumer"
    _ssl_context: ssl.SSLContext = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Build the TLS context now, so a missing file or wrong key password stops
        # startup with a clear error instead of failing on every reconnect.
        object.__setattr__(self, "_ssl_context", self._build_ssl_context())

    def _build_ssl_context(self) -> ssl.SSLContext:
        for name, path in (
            ("RABBITMQ_CA_FILE", self.ca_file),
            ("RABBITMQ_CERT_FILE", self.cert_file),
            ("RABBITMQ_KEY_FILE", self.key_file),
        ):
            if path is not None and not os.path.isfile(path):
                raise FileNotFoundError(f"{name} file not found: {path}")

        # Verifies the broker's certificate against ca_file and checks its hostname.
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=self.ca_file)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(self.cert_file, self.key_file, self.key_password)
        except ssl.SSLError as exc:
            raise ValueError(
                f"Cannot load the client certificate/key ({exc}). Check that the key "
                "matches the certificate and that RABBITMQ_KEY_PASSWORD is right."
            ) from None
        return context

    @classmethod
    def from_env(cls, env_file: Optional[str] = ENV_FILE) -> "ConsumerConfig":
        """Build the config from environment variables.

        The .env file at env_file (ENV_FILE by default) is loaded first; pass
        None to use the process environment only. Variables already set in the
        environment win over the file.
        """
        if env_file is not None:
            _load_env_file(env_file)
            
        return cls(
            queue=_env_str("RABBITMQ_QUEUE"),
            host=_env_str("RABBITMQ_HOST"),
            username=_env_str("RABBITMQ_USER"),
            password=_env_str("RABBITMQ_PASSWORD"),
            ca_file=_env_str("RABBITMQ_CA_FILE"),
            cert_file=_env_str("RABBITMQ_CERT_FILE"),
            key_file=os.environ.get("RABBITMQ_KEY_FILE", "").strip() or None,
            key_password=os.environ.get("RABBITMQ_KEY_PASSWORD") or None,
            port=_env_int("RABBITMQ_PORT", 5671, minimum=1),
            vhost=_env_str("RABBITMQ_VHOST", "/"),
            prefetch_count=_env_int("RABBITMQ_PREFETCH_COUNT", 50, minimum=1),
            heartbeat=_env_int("RABBITMQ_HEARTBEAT", 60, minimum=0),
            requeue_on_error=_env_bool("RABBITMQ_REQUEUE_ON_ERROR", False),
            reconnect_max_delay=_env_int("RABBITMQ_RECONNECT_MAX_DELAY", 30, minimum=1),
            stats_interval=_env_int("RABBITMQ_STATS_INTERVAL", 30, minimum=0),
            connection_name=_env_str("RABBITMQ_CONNECTION_NAME", "rabbit-consumer"),
        )

    def connection_parameters(self) -> pika.ConnectionParameters:
        return pika.ConnectionParameters(
            host=self.host,
            port=self.port,
            virtual_host=self.vhost,
            credentials=pika.PlainCredentials(self.username, self.password),
            heartbeat=self.heartbeat,
            blocked_connection_timeout=300,
            connection_attempts=1,  # retries are handled by RabbitConsumer.run()
            socket_timeout=10,
            ssl_options=pika.SSLOptions(self._ssl_context, self.host),
            client_properties={"connection_name": self.connection_name},
        )


# --------------------------------------------------------------------------- #
# Consumer
# --------------------------------------------------------------------------- #
class RabbitConsumer:
    """Consumes one queue until stop() is called, reconnecting as needed.

    run() and every pika call happen on the thread that calls run(); stop() is
    safe to call from any thread or from a signal handler.
    """

    def __init__(self, config: ConsumerConfig, handler: Handler) -> None:
        self._config = config
        self._handler = handler
        self._stop_event = threading.Event()
        self._connection: Optional[pika.BlockingConnection] = None
        self._reconnect_delay = _INITIAL_RECONNECT_DELAY
        self._last_stats = time.monotonic()
        self.processed = 0
        self.failed = 0

    def stop(self) -> None:
        """Ask the consumer to finish the current message and exit run()."""
        self._stop_event.set()

    @property
    def stopping(self) -> bool:
        return self._stop_event.is_set()

    def run(self) -> None:
        """Consume until stop() is called. Never raises on broker failures."""
        self._stop_event.clear()
        self._last_stats = time.monotonic()

        while not self._stop_event.is_set():
            try:
                self._consume()
            except Exception as exc:  # pika errors, socket errors, broker closes
                if self._stop_event.is_set():
                    break
                delay = self._next_delay()
                log.error("Consumer error: %r; reconnecting in %.1fs", exc, delay)
                self._close()
                self._stop_event.wait(delay)
            finally:
                self._close()

        self._log_stats()
        log.info("Consumer stopped")

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _consume(self) -> None:
        cfg = self._config
        log.info(
            "Connecting to %s:%d vhost=%r queue=%r",
            cfg.host,
            cfg.port,
            cfg.vhost,
            cfg.queue,
        )
        self._connection = pika.BlockingConnection(cfg.connection_parameters())
        channel = self._connection.channel()
        channel.basic_qos(prefetch_count=cfg.prefetch_count)

        consuming_logged = False
        for method, properties, body in channel.consume(
            cfg.queue, auto_ack=False, inactivity_timeout=_POLL_INTERVAL
        ):
            if not consuming_logged:
                # Reaching here means basic.consume succeeded.
                log.info("Consuming from %r (prefetch=%d)", cfg.queue, cfg.prefetch_count)
                self._reconnect_delay = _INITIAL_RECONNECT_DELAY
                consuming_logged = True

            # (None, None, None) means no message arrived within _POLL_INTERVAL.
            if method is not None and properties is not None and body is not None:
                self._on_message(channel, method, properties, body)

            if self._stop_event.is_set():
                break

            self._maybe_log_stats()

        # Graceful stop: hand prefetched-but-unprocessed messages back to the queue.
        requeued = channel.cancel()
        if requeued:
            log.info("Returned %d prefetched messages to the queue", requeued)

    def _on_message(
        self,
        channel: BlockingChannel,
        method: Basic.Deliver,
        properties: BasicProperties,
        body: bytes,
    ) -> None:
        tag = method.delivery_tag
        if tag is None:  # cannot happen for a real delivery; keeps the type checker exact
            raise ValueError("Delivery has no delivery_tag")

        try:
            self._handler(body, properties, method)
        except TemporaryError:
            # Not the message's fault: put it back and let run() back off and reconnect.
            log.exception("Temporary failure (delivery_tag=%s); requeueing and pausing", tag)
            channel.basic_nack(delivery_tag=tag, requeue=True)
            raise
        except Exception:
            # Requeue at most once, so a message that always fails cannot loop forever.
            requeue = self._config.requeue_on_error and not method.redelivered
            log.exception(
                "Handler failed (delivery_tag=%s, redelivered=%s); %s",
                tag,
                method.redelivered,
                "requeueing" if requeue else "rejecting",
            )
            channel.basic_nack(delivery_tag=tag, requeue=requeue)
            self.failed += 1
        else:
            channel.basic_ack(delivery_tag=tag)
            self.processed += 1

    def _next_delay(self) -> float:
        delay = self._reconnect_delay
        self._reconnect_delay = min(delay * 2, float(self._config.reconnect_max_delay))
        return delay * random.uniform(0.5, 1.0)  # jitter so many consumers don't stampede

    def _close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None and connection.is_open:
            try:
                connection.close()
            except Exception:
                log.debug("Error while closing connection", exc_info=True)

    def _maybe_log_stats(self) -> None:
        interval = self._config.stats_interval
        if interval and time.monotonic() - self._last_stats >= interval:
            self._log_stats()

    def _log_stats(self) -> None:
        self._last_stats = time.monotonic()
        log.info(
            "Stats: processed=%d failed=%d",
            self.processed,
            self.failed,
        )


# --------------------------------------------------------------------------- #
# Standalone entry point
# --------------------------------------------------------------------------- #
def _json_default(value: Any) -> Any:
    """Make header values JSON-safe (pika can return bytes, datetimes, Decimals)."""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(value).decode("ascii")
    return str(value)


def save_message_to_file(body: bytes, properties: BasicProperties, method: Basic.Deliver) -> None:
    """Append the message as one JSON line to today's file in MESSAGE_DIR.

    TODO: replace this with a handler that writes to the database. Keep the same
    contract: return only once the message is safely stored; raise TemporaryError
    if the store is unavailable (so the message is kept); raise any other
    exception for a message that can never be stored. Messages can be delivered
    more than once, so the database write should ignore duplicates.
    """
    # NOTE: MESSAGE FORMAT. The body is stored as-is, not parsed, because the format
    # isn't confirmed yet (expected to be JSON). Before writing the database handler,
    # check the saved files: content_type should be "application/json" and every
    # body should be valid JSON. Then parse it here, e.g.:
    #
    #     try:
    #         data = json.loads(body)
    #     except (UnicodeDecodeError, json.JSONDecodeError) as exc:
    #         raise ValueError(f"Message is not valid JSON: {exc}") from exc
    #
    # A plain ValueError (not TemporaryError) rejects the message, since a badly
    # formatted message will never succeed on retry. If the format is not JSON
    # (XML, Protobuf, CSV, ...), swap json.loads for the matching parser.
    try:
        text = body.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        text = base64.b64encode(body).decode("ascii")
        encoding = "base64"

    record = {
        "received_at": datetime.now(timezone.utc).isoformat(),
        "exchange": method.exchange,
        "routing_key": method.routing_key,
        "redelivered": method.redelivered,
        "message_id": properties.message_id,
        "correlation_id": properties.correlation_id,
        "timestamp": properties.timestamp,
        "content_type": properties.content_type,
        "content_encoding": properties.content_encoding,
        "type": properties.type,
        "app_id": properties.app_id,
        "headers": properties.headers,
        "body_encoding": encoding,
        "body": text,
    }
    line = json.dumps(record, default=_json_default, ensure_ascii=False) + "\n"

    path = os.path.join(MESSAGE_DIR, f"messages-{datetime.now(timezone.utc):%Y-%m-%d}.jsonl")
    try:
        os.makedirs(MESSAGE_DIR, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())  # on disk before the message is acked and deleted
    except OSError as exc:
        raise TemporaryError(f"Cannot write to {path}: {exc}") from exc
    log.debug("Saved message (%d bytes) to %s", len(body), path)


def _setup_logging() -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    console = logging.StreamHandler()  # stderr: captured by journald under systemd
    console.setFormatter(formatter)
    root.addHandler(console)

    if LOG_FILE:
        try:
            file_handler = logging.handlers.RotatingFileHandler(
                LOG_FILE,
                maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=LOG_FILE_BACKUP_COUNT,
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("Cannot open log file %s (%s); logging to console only", LOG_FILE, exc)
        else:
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)

    # pika logs every failed attempt with a full traceback; our own log line reports each one.
    logging.getLogger("pika").setLevel(logging.CRITICAL)

    # Log anything that escapes as an uncaught exception, rather than only printing it.
    def _log_uncaught(exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("Uncaught exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _log_uncaught


def main() -> None:
    _setup_logging()
    try:
        config = ConsumerConfig.from_env(ENV_FILE)
        # LOG_LEVEL may come from the .env file, so apply it once that is loaded.
        logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO")
        consumer = RabbitConsumer(config, save_message_to_file)
    except Exception:
        log.exception("Startup failed")
        sys.exit(1)  # non-zero, so systemd records the failure and restarts

    def _shutdown(signum: int, frame: Optional[FrameType]) -> None:
        log.info("Received %s, shutting down", signal.Signals(signum).name)
        consumer.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        consumer.run()
    except Exception:
        log.exception("Consumer crashed")
        sys.exit(1)


if __name__ == "__main__":
    main()
