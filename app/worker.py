"""Training Plan Service worker (same image as the API, separate container):

    python -m app.worker

Loops until SIGTERM/SIGINT:
1. recover generation jobs whose lease expired (worker crash or restart),
2. claim queued/retry-pending jobs and run them in a thread pool (globally at most
   LLM_MAX_CONCURRENT at a time, enforced in the database),
3. consume runcloud.activities (activity matching),
4. publish pending outbox events to runcloud.training-plans / runcloud.workouts.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import httpx

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import create_db_engine, create_session_factory
from app.messaging.consumer import ActivityConsumer, KafkaConsumer, create_kafka_consumer
from app.messaging.publisher import EventProducer, create_kafka_producer, publish_pending
from app.providers import build_provider
from app.providers.base import LLMProvider
from app.services import generation

logger = logging.getLogger("app.worker")

HEARTBEAT_FILE = Path("/tmp/training-worker-heartbeat")
HEARTBEAT_MAX_AGE_SECONDS = 60


def heartbeat_is_fresh(path: Path = HEARTBEAT_FILE) -> bool:
    try:
        return time.time() - path.stat().st_mtime < HEARTBEAT_MAX_AGE_SECONDS
    except OSError:
        return False


class Worker:
    def __init__(
        self,
        settings: Settings,
        *,
        producer: EventProducer | None = None,
        consumer: KafkaConsumer | None = None,
        provider: LLMProvider | None = None,
        consume: bool = True,
    ) -> None:
        self.settings = settings
        self.engine = create_db_engine(settings)
        self.session_factory = create_session_factory(self.engine)
        self.http = httpx.Client(timeout=settings.llm_timeout_seconds)
        self.provider = provider or build_provider(settings, self.http)
        self.producer = producer
        self.kafka_consumer = consumer
        self.consume = consume
        self.activity_consumer: ActivityConsumer | None = None
        self.stopping = threading.Event()
        self.pool = ThreadPoolExecutor(
            max_workers=settings.llm_max_concurrent, thread_name_prefix="generate"
        )
        self.running: set[Future] = set()

    def _producer(self) -> EventProducer:
        if self.producer is None:
            self.producer = create_kafka_producer(self.settings.kafka_bootstrap_servers)
        return self.producer

    def _consumer(self) -> ActivityConsumer:
        if self.activity_consumer is None:
            kafka = self.kafka_consumer or create_kafka_consumer(self.settings)
            self.activity_consumer = ActivityConsumer(
                self.settings, self.session_factory, kafka, sleep=self.stopping.wait
            )
        return self.activity_consumer

    def _run_job(self, job_id) -> None:
        with self.session_factory() as session:
            generation.run_job(session, self.settings, job_id, self.provider)

    def tick(self) -> None:
        """One iteration (also used by tests)."""
        with self.session_factory() as session:
            generation.recover_expired(session, self.settings)
        self.running = {f for f in self.running if not f.done()}
        while len(self.running) < self.settings.llm_max_concurrent:
            with self.session_factory() as session:
                job_id = generation.claim_next(session, self.settings)
            if job_id is None:
                break
            self.running.add(self.pool.submit(self._run_job, job_id))
        if self.consume:
            try:
                self._consumer().poll_once()
            except Exception:
                logger.exception("Consuming activity events failed; will retry")
        try:
            publish_pending(self.session_factory, self._producer(), self.settings.outbox_batch_size)
        except Exception:
            logger.exception("Outbox publishing failed; events remain pending")

    def run_forever(self) -> None:
        logger.info(
            "Worker started (provider=%s, model=%s, concurrency=%d)",
            self.provider.name,
            self.provider.model,
            self.settings.llm_max_concurrent,
        )
        while not self.stopping.is_set():
            try:
                self.tick()
                HEARTBEAT_FILE.touch()
            except Exception:
                logger.exception("Worker iteration failed; retrying")
            self.stopping.wait(self.settings.worker_poll_seconds)
        self.close()

    def close(self) -> None:
        logger.info("Worker stopping: waiting for running jobs")
        self.pool.shutdown(wait=True)
        if self.producer is not None:
            self.producer.flush(10)
        if self.activity_consumer is not None:
            self.activity_consumer.consumer.close()
        self.http.close()
        self.engine.dispose()


def main() -> None:
    import sys

    if sys.argv[1:] == ["--healthcheck"]:
        raise SystemExit(0 if heartbeat_is_fresh() else 1)
    settings = get_settings()
    configure_logging(settings.log_level)
    worker = Worker(settings)

    def stop(signum: int, _frame: object) -> None:
        logger.info("Received signal %d", signum)
        worker.stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    worker.run_forever()


if __name__ == "__main__":
    main()
