import asyncio
import json
import logging
import random
from typing import Any, Callable
import uuid

from redis.exceptions import RedisError

from app.realtime.manager import ConnectionManager
from app.realtime.publisher import EventPublisher, InMemoryEventPublisher
from app.realtime.redis_client import create_async_redis_client, sanitize_redis_url

logger = logging.getLogger(__name__)


class RedisEventPublisher(EventPublisher):
    """Redis Pub/Sub backed EventPublisher for multi-instance fanout.

    Preserves:
    - Single-writer ConnectionManager queues
    - Per-match monotonic ball sequence ordering
    - Self-origin echo suppression
    - Non-blocking background publish queue (never stalls simulator > 3s on Redis timeout)
    - Publish retry + dirty-match catchup notification
    - Bounded reconnect backoff and idle PostgreSQL catchup when subscriber stays connected
    """

    def __init__(
        self,
        manager: ConnectionManager,
        *,
        redis_url: str,
        channel_prefix: str = "krikbuzz",
        replay_fetcher: Callable[[str, int], list[dict[str, Any]]] | None = None,
        reorder_flush_delay_seconds: float = 0.15,
        socket_timeout_seconds: float = 5.0,
        connect_timeout_seconds: float = 5.0,
        reconnect_initial_seconds: float = 0.5,
        reconnect_max_seconds: float = 10.0,
        publish_timeout_seconds: float = 0.8,
        catchup_interval_seconds: float = 5.0,
        max_publish_queue_size: int = 512,
        tls_cert_reqs: str = "required",
        instance_id: str | None = None,
        async_redis_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.manager = manager
        self.redis_url = redis_url
        self.channel_prefix = (channel_prefix or "krikbuzz").strip().rstrip(":")
        self.replay_fetcher = replay_fetcher
        self.socket_timeout_seconds = max(0.5, float(socket_timeout_seconds))
        self.connect_timeout_seconds = max(0.5, float(connect_timeout_seconds))
        self.reconnect_initial_seconds = max(0.05, float(reconnect_initial_seconds))
        self.reconnect_max_seconds = max(
            self.reconnect_initial_seconds,
            float(reconnect_max_seconds),
        )
        self.publish_timeout_seconds = max(0.1, float(publish_timeout_seconds))
        self.catchup_interval_seconds = max(0.1, float(catchup_interval_seconds))
        self.max_publish_queue_size = max(16, int(max_publish_queue_size))
        self.tls_cert_reqs = tls_cert_reqs
        self.instance_id = instance_id or uuid.uuid4().hex
        self._async_redis_factory = async_redis_factory or create_async_redis_client

        self._local_publisher = InMemoryEventPublisher(
            manager,
            reorder_flush_delay_seconds=reorder_flush_delay_seconds,
            replay_fetcher=replay_fetcher,
        )

        self._pub_client: Any = None
        self._publish_queue: asyncio.Queue[tuple[str, str, str, str]] | None = None
        self._publish_task: asyncio.Task[None] | None = None
        self._subscriber_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._subscribed_event: asyncio.Event | None = None
        self._startup_error: Exception | None = None

        self._connected = False
        self._has_connected_once = False
        self._last_ball_activity_at: dict[str, float] = {}
        self._dirty_matches: set[str] = set()

        self.published_events = 0
        self.received_events = 0
        self.ignored_self_events = 0
        self.reconnect_count = 0
        self.publish_errors = 0
        self.recovered_balls = 0

    @property
    def pattern_channel(self) -> str:
        return f"{self.channel_prefix}:match:*"

    def match_channel(self, match_id: str) -> str:
        return f"{self.channel_prefix}:match:{match_id}"

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_subscriber_running(self) -> bool:
        return self._subscriber_task is not None and not self._subscriber_task.done()

    @property
    def is_publisher_running(self) -> bool:
        return self._publish_task is not None and not self._publish_task.done()

    def stats(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "redis_target": sanitize_redis_url(self.redis_url),
            "channel_prefix": self.channel_prefix,
            "connected": self._connected,
            "subscriber_running": self.is_subscriber_running,
            "publisher_running": self.is_publisher_running,
            "publish_queue_depth": self._publish_queue.qsize() if self._publish_queue else 0,
            "published_events": self.published_events,
            "received_events": self.received_events,
            "ignored_self_events": self.ignored_self_events,
            "reconnect_count": self.reconnect_count,
            "publish_errors": self.publish_errors,
            "recovered_balls": self.recovered_balls,
        }

    def _create_client(
        self,
        *,
        health_check_interval: int = 15,
        socket_timeout: float | None = None,
    ) -> Any:
        return self._async_redis_factory(
            self.redis_url,
            socket_timeout=socket_timeout if socket_timeout is not None else self.socket_timeout_seconds,
            socket_connect_timeout=self.connect_timeout_seconds,
            tls_cert_reqs=self.tls_cert_reqs,
            health_check_interval=health_check_interval,
        )

    async def start(self) -> None:
        """Initialize Redis publish client/queue and confirm initial Pub/Sub subscription."""
        if self.is_subscriber_running:
            return

        self._stop_event = asyncio.Event()
        self._subscribed_event = asyncio.Event()
        self._startup_error = None
        self._connected = False
        self._publish_queue = asyncio.Queue(maxsize=self.max_publish_queue_size)

        pub_client = self._create_client()
        try:
            await asyncio.wait_for(pub_client.ping(), timeout=self.connect_timeout_seconds)
        except Exception as exc:
            await self._safe_close_client(pub_client)
            raise RuntimeError(
                f"Failed connecting to Redis at {sanitize_redis_url(self.redis_url)}: {type(exc).__name__}"
            ) from exc

        self._pub_client = pub_client
        self._publish_task = asyncio.create_task(
            self._publish_loop(),
            name=f"redis-pubsub-publisher-{self.instance_id[:8]}",
        )
        self._subscriber_task = asyncio.create_task(
            self._subscriber_loop(),
            name=f"redis-pubsub-subscriber-{self.instance_id[:8]}",
        )

        try:
            await asyncio.wait_for(
                self._subscribed_event.wait(),
                timeout=self.connect_timeout_seconds,
            )
        except TimeoutError as exc:
            await self.close()
            raise RuntimeError(
                f"Timed out subscribing to Redis Pub/Sub channel {self.pattern_channel}"
            ) from exc

        if self._startup_error is not None:
            err = self._startup_error
            await self.close()
            raise RuntimeError(
                f"Failed initializing Redis Pub/Sub subscriber: {type(err).__name__}"
            ) from err

    def _enqueue_publish(self, match_id: str, kind: str, payload: dict[str, Any]) -> None:
        if self._publish_queue is None:
            return
        envelope = {
            "origin_instance_id": self.instance_id,
            "kind": kind,
            "match_id": match_id,
            "payload": payload,
        }
        encoded = json.dumps(envelope, separators=(",", ":"))
        item = (self.match_channel(match_id), match_id, kind, encoded)

        if self._publish_queue.full():
            try:
                _, evicted_match, _, _ = self._publish_queue.get_nowait()
                self._publish_queue.task_done()
                self._dirty_matches.add(evicted_match)
                self.publish_errors += 1
            except asyncio.QueueEmpty:
                pass

        try:
            self._publish_queue.put_nowait(item)
        except asyncio.QueueFull:
            self._dirty_matches.add(match_id)
            self.publish_errors += 1

    async def _send_with_retry(self, channel: str, match_id: str, kind: str, encoded: str) -> bool:
        """Publish one envelope with bounded timeout and single fast retry."""
        for attempt in range(2):
            if self._pub_client is None:
                self._pub_client = self._create_client()
            try:
                await asyncio.wait_for(
                    self._pub_client.publish(channel, encoded),
                    timeout=self.publish_timeout_seconds,
                )
                self.published_events += 1
                return True
            except asyncio.CancelledError:
                raise
            except (RedisError, OSError, TimeoutError) as exc:
                self.publish_errors += 1
                self._dirty_matches.add(match_id)
                logger.warning(
                    "Redis publish failed for match_id=%s kind=%s attempt=%d (%s)",
                    match_id,
                    kind,
                    attempt + 1,
                    type(exc).__name__,
                )
                broken = self._pub_client
                self._pub_client = None
                if broken is not None:
                    await self._safe_close_client(broken)
                if attempt == 0 and self._stop_event is not None and not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=0.15)
                        return False
                    except TimeoutError:
                        pass
        return False

    async def _publish_loop(self) -> None:
        """Ordered non-blocking Redis publish worker keeping simulator/HTTP responsive."""
        assert self._publish_queue is not None
        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                try:
                    item = await asyncio.wait_for(self._publish_queue.get(), timeout=0.5)
                except TimeoutError:
                    continue

                channel, match_id, kind, encoded = item
                try:
                    ok = await self._send_with_retry(channel, match_id, kind, encoded)
                    if ok and match_id in self._dirty_matches:
                        hint = json.dumps(
                            {
                                "origin_instance_id": self.instance_id,
                                "kind": "notification",
                                "match_id": match_id,
                                "payload": {
                                    "type": "sync_required",
                                    "match_id": match_id,
                                    "reason": "redis_publish_recovered",
                                },
                            },
                            separators=(",", ":"),
                        )
                        try:
                            if self._pub_client is not None:
                                await asyncio.wait_for(
                                    self._pub_client.publish(channel, hint),
                                    timeout=self.publish_timeout_seconds,
                                )
                                self._dirty_matches.discard(match_id)
                        except (RedisError, OSError, TimeoutError):
                            pass
                finally:
                    self._publish_queue.task_done()
        except asyncio.CancelledError:
            raise

    async def publish_delivery(self, match_id: str, event: dict[str, Any]) -> None:
        """Broadcast locally in sequence order and enqueue committed ball for Redis fanout."""
        self._last_ball_activity_at[match_id] = asyncio.get_running_loop().time()
        await self._local_publisher.publish_delivery(match_id, event)
        self._enqueue_publish(match_id, "ball", event)
        await asyncio.sleep(0)

    async def publish_event(self, match_id: str, event: dict[str, Any]) -> None:
        """Broadcast non-ball notification locally and enqueue for Redis fanout."""
        await self._local_publisher.publish_event(match_id, event)
        self._enqueue_publish(match_id, "notification", event)
        await asyncio.sleep(0)

    async def _handle_pubsub_message(self, message: dict[str, Any]) -> None:
        if not isinstance(message, dict) or message.get("type") not in ("pmessage", "message"):
            return

        raw_data = message.get("data")
        if not isinstance(raw_data, str) or not raw_data:
            return

        try:
            envelope = json.loads(raw_data)
        except ValueError:
            logger.warning("Ignored malformed JSON message from Redis Pub/Sub")
            return

        if not isinstance(envelope, dict):
            return

        if envelope.get("origin_instance_id") == self.instance_id:
            self.ignored_self_events += 1
            return

        match_id = envelope.get("match_id")
        kind = envelope.get("kind")
        payload = envelope.get("payload")
        if not isinstance(match_id, str) or not match_id or not isinstance(payload, dict):
            return

        self.received_events += 1
        if kind == "ball":
            self._last_ball_activity_at[match_id] = asyncio.get_running_loop().time()
            await self._local_publisher.publish_delivery(match_id, payload)
        elif kind == "notification":
            await self._local_publisher.publish_event(match_id, payload)

    async def _recover_matches_from_db(self, *, reason: str, force_sync_signal: bool) -> None:
        """Recover any committed DB balls ahead of live subscriber cursors."""
        if self.replay_fetcher is None:
            if force_sync_signal:
                for match_id in await self.manager.active_match_ids():
                    await self.manager.broadcast_notification(
                        match_id,
                        {
                            "type": "sync_required",
                            "match_id": match_id,
                            "reason": reason,
                        },
                    )
            return

        seq_map = await self.manager.min_live_seq_by_match()
        if not seq_map:
            return

        now = asyncio.get_running_loop().time()
        for match_id, min_seq in seq_map.items():
            try:
                missed = await asyncio.to_thread(self.replay_fetcher, match_id, min_seq)
            except Exception:
                logger.warning(
                    "Failed DB catchup query (reason=%s) for match_id=%s",
                    reason,
                    match_id,
                )
                continue

            self._last_ball_activity_at[match_id] = now

            if missed:
                for event in missed:
                    event_seq = int(event["seq"])
                    local_last = self._local_publisher.get_last_published_seq(match_id) or 0
                    if event_seq <= local_last:
                        await self.manager.broadcast(match_id, event)
                    else:
                        await self._local_publisher.publish_delivery(match_id, event)
                    self.recovered_balls += 1

            if missed or force_sync_signal:
                await self.manager.broadcast_notification(
                    match_id,
                    {
                        "type": "sync_required",
                        "match_id": match_id,
                        "reason": reason,
                    },
                )

    async def _idle_catchup_if_due(self) -> None:
        """Poll DB only for matches with active local WebSockets that have been quiet."""
        if self.replay_fetcher is None:
            return
        seq_map = await self.manager.min_live_seq_by_match()
        if not seq_map:
            return

        now = asyncio.get_running_loop().time()
        due_matches: dict[str, int] = {}
        for mid, min_seq in seq_map.items():
            last_at = self._last_ball_activity_at.get(mid)
            if last_at is None:
                # Start the quiet timer from when the match first becomes active locally.
                self._last_ball_activity_at[mid] = now
                continue
            if (now - last_at) >= self.catchup_interval_seconds:
                due_matches[mid] = min_seq

        if not due_matches:
            return

        for match_id, min_seq in due_matches.items():
            self._last_ball_activity_at[match_id] = now
            try:
                missed = await asyncio.to_thread(self.replay_fetcher, match_id, min_seq)
            except Exception:
                continue

            if not missed:
                continue

            for event in missed:
                event_seq = int(event["seq"])
                local_last = self._local_publisher.get_last_published_seq(match_id) or 0
                if event_seq <= local_last:
                    await self.manager.broadcast(match_id, event)
                else:
                    await self._local_publisher.publish_delivery(match_id, event)
                self.recovered_balls += 1

            await self.manager.broadcast_notification(
                match_id,
                {
                    "type": "sync_required",
                    "match_id": match_id,
                    "reason": "idle_catchup_recovery",
                },
            )

    async def _subscriber_loop(self) -> None:
        backoff_attempt = 0
        poll_slice = min(0.5, self.catchup_interval_seconds)

        while self._stop_event is not None and not self._stop_event.is_set():
            sub_client = None
            pubsub = None
            try:
                sub_client = self._create_client(
                    health_check_interval=15,
                    socket_timeout=max(5.0, self.socket_timeout_seconds),
                )
                pubsub = sub_client.pubsub(ignore_subscribe_messages=True)
                await asyncio.wait_for(
                    pubsub.psubscribe(self.pattern_channel),
                    timeout=self.connect_timeout_seconds,
                )

                self._connected = True
                backoff_attempt = 0

                if not self._has_connected_once:
                    self._has_connected_once = True
                    if self._subscribed_event is not None:
                        self._subscribed_event.set()
                else:
                    self.reconnect_count += 1
                    logger.info(
                        "Redis Pub/Sub subscriber reconnected (attempt=%d); recovering active matches",
                        self.reconnect_count,
                    )
                    await self._recover_matches_from_db(
                        reason="redis_reconnect",
                        force_sync_signal=True,
                    )

                last_ping_at = asyncio.get_running_loop().time()

                while not self._stop_event.is_set():
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=poll_slice)
                    if msg is not None:
                        await self._handle_pubsub_message(msg)
                        last_ping_at = asyncio.get_running_loop().time()
                        continue

                    await self._idle_catchup_if_due()

                    now = asyncio.get_running_loop().time()
                    if now - last_ping_at >= 15.0:
                        await asyncio.wait_for(
                            sub_client.ping(),
                            timeout=self.socket_timeout_seconds,
                        )
                        last_ping_at = now

            except asyncio.CancelledError:
                self._connected = False
                raise
            except (RedisError, OSError, TimeoutError, ConnectionError) as exc:
                self._connected = False
                if not self._has_connected_once:
                    self._startup_error = exc
                    if self._subscribed_event is not None:
                        self._subscribed_event.set()
                    return

                backoff_attempt += 1
                base_delay = min(
                    self.reconnect_max_seconds,
                    self.reconnect_initial_seconds * (2 ** min(backoff_attempt - 1, 6)),
                )
                jitter = random.uniform(0.0, min(0.35, base_delay * 0.35))
                delay = base_delay + jitter
                logger.warning(
                    "Redis Pub/Sub connection lost (%s); reconnecting in %.2fs",
                    type(exc).__name__,
                    delay,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except TimeoutError:
                    pass
            finally:
                self._connected = False
                if pubsub is not None:
                    try:
                        await asyncio.wait_for(pubsub.aclose(), timeout=1.0)
                    except AttributeError:
                        try:
                            await asyncio.wait_for(pubsub.close(), timeout=1.0)
                        except Exception:
                            pass
                    except Exception:
                        pass
                if sub_client is not None:
                    await self._safe_close_client(sub_client)

    async def _safe_close_client(self, client: Any) -> None:
        try:
            await client.aclose()
        except Exception:
            try:
                await client.close()
            except Exception:
                pass

    async def close(self) -> None:
        """Stop publish/subscriber tasks, close Redis clients, and flush local dispatcher."""
        if self._stop_event is not None:
            self._stop_event.set()

        for task_attr in ("_publish_task", "_subscriber_task"):
            task = getattr(self, task_attr, None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            setattr(self, task_attr, None)

        self._connected = False

        if self._pub_client is not None:
            await self._safe_close_client(self._pub_client)
            self._pub_client = None

        await self._local_publisher.close()
