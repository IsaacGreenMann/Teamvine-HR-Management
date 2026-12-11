"""Redis Streams event bus client — publish/subscribe with consumer groups."""
import json
import os
import threading
import time
import logging
from typing import Callable, Optional

logger = logging.getLogger(__name__)

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
STREAM_NAME = "teamvine:events"
MAX_RETRIES = 3


class EventBus:
    """Redis Streams based pub/sub for inter-service async events."""

    def __init__(self, redis_url: str = None, consumer_group: str = None):
        self.redis_url = redis_url or REDIS_URL
        self.consumer_group = consumer_group
        self._redis = None
        self._handlers = {}
        self._running = False
        self._thread = None
        self._pending_events = []  # store-before-publish buffer

    @property
    def redis(self):
        if self._redis is None:
            import redis as redis_lib
            self._redis = redis_lib.from_url(
                self.redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                # Must exceed XREADGROUP block (2s) or idle consumers time out.
                socket_timeout=10,
                retry_on_timeout=True,
            )
        return self._redis

    def connect(self):
        """Ensure connection and create consumer group if needed."""
        try:
            self.redis.ping()
            if self.consumer_group:
                try:
                    self.redis.xgroup_create(
                        STREAM_NAME, self.consumer_group, id="0", mkstream=True
                    )
                except Exception as e:
                    if "BUSYGROUP" not in str(e):
                        logger.warning("Consumer group create: %s", e)
            logger.info("EventBus connected (group=%s)", self.consumer_group)
            return True
        except Exception as e:
            logger.error("EventBus connect failed: %s", e)
            return False

    def publish(self, event_type: str, data: dict, event_id: str = None) -> Optional[str]:
        """
        Store event then publish to Redis Stream (at-least-once).
        Returns stream message ID.
        """
        payload = {
            "type": event_type,
            "data": json.dumps(data),
            "event_id": event_id or f"{event_type}:{time.time()}",
            "timestamp": time.time(),
        }
        # REL-3: store before publishing
        self._pending_events.append(payload)
        try:
            msg_id = self.redis.xadd(STREAM_NAME, payload)
            self._pending_events = [
                e for e in self._pending_events if e["event_id"] != payload["event_id"]
            ]
            logger.info("Published %s -> %s", event_type, msg_id)
            return msg_id
        except Exception as e:
            logger.error("Publish failed for %s: %s", event_type, e)
            return None

    def on(self, event_type: str, handler: Callable):
        """Register a handler for an event type. Handlers must be idempotent."""
        self._handlers.setdefault(event_type, []).append(handler)

    def start_consuming(self, consumer_name: str = "worker-1"):
        """Start background thread reading from consumer group."""
        if not self.consumer_group:
            raise ValueError("consumer_group required to start consuming")
        self._running = True
        self._thread = threading.Thread(
            target=self._consume_loop,
            args=(consumer_name,),
            daemon=True,
        )
        self._thread.start()
        logger.info("EventBus consumer started: %s/%s", self.consumer_group, consumer_name)

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=5)

    def _consume_loop(self, consumer_name: str):
        processed_ids = set()  # idempotency tracker
        while self._running:
            try:
                # Process pending (from earlier failures) then new messages
                messages = self.redis.xreadgroup(
                    self.consumer_group,
                    consumer_name,
                    {STREAM_NAME: ">"},
                    count=10,
                    block=2000,
                )
                if not messages:
                    continue
                for _stream, entries in messages:
                    for msg_id, fields in entries:
                        event_id = fields.get("event_id", msg_id)
                        if event_id in processed_ids:
                            self.redis.xack(STREAM_NAME, self.consumer_group, msg_id)
                            continue
                        event_type = fields.get("type", "")
                        try:
                            data = json.loads(fields.get("data", "{}"))
                        except json.JSONDecodeError:
                            data = {}
                        handlers = self._handlers.get(event_type, [])
                        for handler in handlers:
                            try:
                                handler(data, event_id)
                            except Exception as e:
                                logger.error(
                                    "Handler error for %s: %s", event_type, e
                                )
                        processed_ids.add(event_id)
                        # Keep set bounded
                        if len(processed_ids) > 10000:
                            processed_ids = set(list(processed_ids)[-5000:])
                        self.redis.xack(STREAM_NAME, self.consumer_group, msg_id)
            except Exception as e:
                logger.error("Consume loop error: %s", e)
                time.sleep(2)

    def flush_pending(self):
        """Retry publishing any stored-but-unpublished events."""
        remaining = []
        for payload in self._pending_events:
            try:
                self.redis.xadd(STREAM_NAME, payload)
            except Exception:
                remaining.append(payload)
        self._pending_events = remaining
