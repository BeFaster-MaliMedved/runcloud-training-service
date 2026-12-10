"""Consumer of runcloud.activities: keeps activity_facts current and drives matching.

- Schema validation: the envelope (v1) and the payload of handled types are validated with
  Pydantic; anything else is a failed message.
- Idempotency: the event_id is inserted into processed_messages in the same transaction as the
  effects, so a redelivered event is skipped.
- Ordering: the topic is keyed by user, so one user's events arrive in order; an older event
  (by occurred_at) never overwrites newer facts.
- Failures: an invalid message is stored in failed_messages and skipped. A processing error
  (e.g. database outage) is retried with backoff up to CONSUMER_MAX_ATTEMPTS, then stored in
  failed_messages. If even that is impossible, the consumer seeks back and the message is
  redelivered later. Offsets are committed only after a message has been handled.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.models import ActivityFact, FailedMessage, ProcessedMessage
from app.services import matching

logger = logging.getLogger(__name__)
HANDLED_TYPES = frozenset({"activity.imported", "activity.updated", "activity.deleted"})


class InvalidMessage(Exception):
    pass


class Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    envelope_version: Literal[1]
    event_id: uuid.UUID
    event_type: str = Field(min_length=1, max_length=100)
    schema_version: int = Field(ge=1)
    occurred_at: datetime
    producer: str
    correlation_id: str = Field(max_length=128)
    causation_id: str | None = None
    user_id: str = Field(min_length=3, max_length=160)
    aggregate_id: str | None = None
    payload: dict[str, Any]


class ActivityPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    activity_id: uuid.UUID
    source: str = Field(max_length=32)
    local_date: date
    distance_m: float | None = Field(default=None, ge=0)
    moving_duration_s: float | None = Field(default=None, ge=0)
    elapsed_duration_s: float | None = Field(default=None, ge=0)
    average_pace_s_per_km: float | None = None
    average_heart_rate: int | None = None


class ActivityUpserted(BaseModel):
    model_config = ConfigDict(extra="ignore")
    activity: ActivityPayload


class ActivityDeleted(BaseModel):
    model_config = ConfigDict(extra="ignore")
    activity_id: uuid.UUID


def parse(value: bytes | None) -> Envelope:
    try:
        return Envelope.model_validate(json.loads(value or b""))
    except (ValueError, ValidationError) as exc:
        raise InvalidMessage(f"Invalid envelope: {str(exc)[:300]}") from None


def process(session: Session, settings: Settings, value: bytes | None, topic: str) -> str:
    """Handle one message in one transaction. Returns what happened (for logs and tests)."""
    envelope = parse(value)
    if envelope.event_type not in HANDLED_TYPES:
        return "ignored"
    if envelope.schema_version != 1:
        raise InvalidMessage(
            f"Unsupported schema_version {envelope.schema_version} for {envelope.event_type}"
        )
    try:
        payload: ActivityUpserted | ActivityDeleted = (
            ActivityDeleted.model_validate(envelope.payload)
            if envelope.event_type == "activity.deleted"
            else ActivityUpserted.model_validate(envelope.payload)
        )
    except ValidationError as exc:
        raise InvalidMessage(f"Invalid {envelope.event_type} payload: {str(exc)[:300]}") from None

    claimed = session.execute(
        insert(ProcessedMessage)
        .values(event_id=envelope.event_id, topic=topic, event_type=envelope.event_type)
        .on_conflict_do_nothing()
        .returning(ProcessedMessage.event_id)
    ).first()
    if claimed is None:
        session.rollback()
        return "duplicate"

    user_key = envelope.user_id
    causation = str(envelope.event_id)
    if isinstance(payload, ActivityDeleted):
        fact = session.get(ActivityFact, payload.activity_id, with_for_update=True)
        if fact is not None and fact.user_key != user_key:
            raise InvalidMessage("Activity belongs to another user")
        if fact is not None:
            fact.deleted = True
            fact.source_event_at = max(fact.source_event_at, envelope.occurred_at)
        outcome = matching.on_activity_deleted(
            session,
            settings,
            payload.activity_id,
            user_key,
            correlation_id=envelope.correlation_id,
            causation_id=causation,
        )
        session.commit()
        return outcome

    activity = payload.activity
    fact = session.get(ActivityFact, activity.activity_id, with_for_update=True)
    if fact is not None and fact.user_key != user_key:
        raise InvalidMessage("Activity belongs to another user")
    if fact is not None and (fact.deleted or fact.source_event_at > envelope.occurred_at):
        session.commit()  # remember the event id; the newer state wins
        return "stale"
    if fact is None:
        fact = ActivityFact(activity_id=activity.activity_id, user_key=user_key)
        session.add(fact)
    fact.local_date = activity.local_date
    fact.source = activity.source
    fact.distance_m = activity.distance_m or 0.0
    fact.duration_s = activity.moving_duration_s or activity.elapsed_duration_s
    fact.average_pace_s_per_km = activity.average_pace_s_per_km
    fact.average_heart_rate = activity.average_heart_rate
    fact.deleted = False
    fact.source_event_at = envelope.occurred_at
    session.flush()
    outcome = matching.on_activity_upserted(
        session, settings, fact, correlation_id=envelope.correlation_id, causation_id=causation
    )
    session.commit()
    return outcome


class KafkaMessage(Protocol):
    def error(self) -> Any: ...
    def value(self) -> bytes | None: ...
    def topic(self) -> str: ...
    def partition(self) -> int: ...
    def offset(self) -> int: ...


class KafkaConsumer(Protocol):
    def consume(self, num_messages: int, timeout: float) -> list[Any]: ...
    def commit(self, message: Any, asynchronous: bool) -> Any: ...
    def seek(self, partition: Any) -> None: ...
    def close(self) -> None: ...


def create_kafka_consumer(settings: Settings) -> KafkaConsumer:
    from confluent_kafka import Consumer

    consumer = Consumer(
        {
            "bootstrap.servers": settings.kafka_bootstrap_servers,
            "group.id": settings.kafka_consumer_group,
            "client.id": "training-service-activities",
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
        }
    )
    consumer.subscribe([settings.kafka_activities_topic])
    return consumer


class ActivityConsumer:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        consumer: KafkaConsumer,
        sleep: Any = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.consumer = consumer
        import time

        self.sleep = sleep or time.sleep

    def poll_once(self, max_messages: int = 50, timeout: float = 0.2) -> list[str]:
        outcomes = []
        for message in self.consumer.consume(max_messages, timeout):
            if message.error():
                logger.warning("Kafka consumer error: %s", message.error())
                continue
            outcome = self.handle(message)
            if outcome is None:  # could not even record the failure: redeliver later
                self._seek_back(message)
                break
            self.consumer.commit(message=message, asynchronous=False)
            outcomes.append(outcome)
        return outcomes

    def handle(self, message: KafkaMessage) -> str | None:
        for attempt in range(1, self.settings.consumer_max_attempts + 1):
            try:
                with self.session_factory() as session:
                    return process(session, self.settings, message.value(), message.topic())
            except InvalidMessage as exc:
                return self._record_failure(message, str(exc), "invalid")
            except Exception as exc:  # database outage, bug: retry with backoff
                logger.warning(
                    "Processing %s[%s]@%s failed (attempt %d): %s",
                    message.topic(),
                    message.partition(),
                    message.offset(),
                    attempt,
                    type(exc).__name__,
                )
                if attempt < self.settings.consumer_max_attempts:
                    self.sleep(min(2**attempt, 30))
                    continue
                return self._record_failure(message, f"{type(exc).__name__}: {exc}", "failed")
        return None  # pragma: no cover

    def _record_failure(self, message: KafkaMessage, error: str, outcome: str) -> str | None:
        raw = (message.value() or b"").decode("utf-8", errors="replace")
        event_id = None
        try:
            event_id = str(json.loads(raw).get("event_id"))[:64]
        except (ValueError, AttributeError):
            event_id = None
        try:
            with self.session_factory() as session:
                session.add(
                    FailedMessage(
                        topic=message.topic(),
                        partition=message.partition(),
                        offset=message.offset(),
                        event_id=event_id,
                        error=error[:1000],
                        raw=raw[:10000],
                    )
                )
                session.commit()
        except Exception:
            logger.exception("Could not record a failed message; it will be redelivered")
            return None
        logger.error(
            "Message %s[%s]@%s skipped: %s",
            message.topic(),
            message.partition(),
            message.offset(),
            error[:200],
        )
        return outcome

    def _seek_back(self, message: KafkaMessage) -> None:
        from confluent_kafka import TopicPartition

        self.consumer.seek(TopicPartition(message.topic(), message.partition(), message.offset()))
