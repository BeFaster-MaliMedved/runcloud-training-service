"""Outbox publisher: pending outbox rows -> Kafka, marked published only after broker ack.

Delivery is at least once: if the process dies between the broker ack and the commit, the event
is sent again. Consumers deduplicate on `event_id`.

Ordering per user: rows are published in insertion order (`sequence`). While an earlier event of
a user waits for a retry, that user's later events are held back, so a retried event is never
overtaken across batches. Only one publisher runs at a time (PostgreSQL advisory lock), so
several worker replicas cannot interleave. Within one batch, in-order delivery per partition is
the idempotent producer's guarantee.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import and_, exists, select, text
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.db.models import OutboxEvent

logger = logging.getLogger(__name__)
MAX_BACKOFF_SECONDS = 300
# Arbitrary constant identifying the training outbox publisher's advisory lock.
OUTBOX_LOCK_KEY = 7_303_011


class EventProducer(Protocol):
    """The subset of confluent_kafka.Producer used here (a fake in tests)."""

    def produce(
        self,
        topic: str,
        value: bytes,
        key: bytes,
        headers: list[tuple[str, bytes]],
        on_delivery: Callable[[Any, Any], None],
    ) -> None: ...

    def flush(self, timeout: float) -> int: ...


def create_kafka_producer(bootstrap_servers: str) -> EventProducer:
    from confluent_kafka import Producer

    return Producer(
        {
            "bootstrap.servers": bootstrap_servers,
            "client.id": "training-service-outbox",
            "acks": "all",
            "enable.idempotence": True,
            "message.timeout.ms": 15000,
            "socket.timeout.ms": 10000,
        }
    )


def publish_pending(
    session_factory: sessionmaker[Session],
    producer: EventProducer,
    batch_size: int,
    flush_timeout: float = 20.0,
) -> tuple[int, int]:
    """Publish one batch (each row names its topic). Returns (published, failed)."""
    with session_factory() as session:
        locked = session.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": OUTBOX_LOCK_KEY}
        ).scalar()
        if not locked:
            return 0, 0  # another publisher is running
        now = datetime.now(UTC)
        earlier = aliased(OutboxEvent)
        held_back = exists().where(
            and_(
                earlier.user_key == OutboxEvent.user_key,
                earlier.status == "pending",
                earlier.next_attempt_at > now,
                earlier.sequence < OutboxEvent.sequence,
            )
        )
        rows = session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.status == "pending", OutboxEvent.next_attempt_at <= now, ~held_back)
            .order_by(OutboxEvent.sequence)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not rows:
            return 0, 0

        outcome: dict[str, str | None] = {}

        def delivered(event_id: str) -> Callable[[Any, Any], None]:
            # Bound to the row: librdkafka delivery reports do not carry the message headers,
            # so the event id must not be read back from the reported message.
            def report(error: Any, _message: Any) -> None:
                outcome[event_id] = str(error) if error is not None else None

            return report

        for row in rows:
            producer.produce(
                row.topic,  # runcloud.training-plans or runcloud.workouts
                value=json.dumps(row.envelope, separators=(",", ":")).encode(),
                # Keyed by user: all events of one user land on one partition, in order.
                key=row.user_key.encode(),
                headers=[
                    ("event_id", str(row.id).encode()),
                    ("event_type", row.event_type.encode()),
                    ("schema_version", str(row.schema_version).encode()),
                ],
                on_delivery=delivered(str(row.id)),
            )
        producer.flush(flush_timeout)

        now = datetime.now(UTC)
        published = failed = 0
        failed_users: set[str] = set()
        for row in rows:
            key = str(row.id)
            if key in outcome and outcome[key] is None:
                if row.user_key in failed_users:
                    logger.warning("Outbox: event %s delivered after an earlier failure", key)
                row.status = "published"
                row.published_at = now
                published += 1
            else:
                failed_users.add(row.user_key)
                row.attempts += 1
                row.last_error = (outcome.get(key) or "no broker acknowledgement")[:1000]
                row.next_attempt_at = now + timedelta(
                    seconds=min(2**row.attempts, MAX_BACKOFF_SECONDS)
                )
                failed += 1
        session.commit()
    if failed:
        logger.warning("Outbox: %d event(s) not acknowledged by Kafka; will retry", failed)
    return published, failed
