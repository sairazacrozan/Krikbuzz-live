import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import logging
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class ClientSubscription:
    """Per-connection WebSocket state with bounded queue and single writer task."""

    websocket: WebSocket
    match_id: str
    queue: asyncio.Queue[dict[str, Any]]
    last_enqueued_seq: int = 0
    is_replaying: bool = True
    replay_buffer: list[dict[str, Any]] = field(default_factory=list)
    writer_task: asyncio.Task[None] | None = None
    closed: bool = False


class ConnectionManager:
    """Single-process asynchronous WebSocket hub grouped by match_id.

    Note: An in-memory ConnectionManager only tracks WebSocket connections local
    to this Python process. Multi-instance deployments require an external
    Pub/Sub broker (such as Redis Pub/Sub in a future phase) behind EventPublisher
    to fan out events across worker processes.
    """

    def __init__(
        self,
        max_queue_size: int = 64,
        max_replay_buffer_size: int = 256,
        send_timeout_seconds: float = 5.0,
        heartbeat_seconds: float = 25.0,
    ) -> None:
        self.max_queue_size = max(1, int(max_queue_size))
        self.max_replay_buffer_size = max(16, int(max_replay_buffer_size))
        self.send_timeout_seconds = max(0.2, float(send_timeout_seconds))
        self.heartbeat_seconds = max(1.0, float(heartbeat_seconds))

        self._lock = asyncio.Lock()
        self._connections: dict[str, set[ClientSubscription]] = defaultdict(set)

    async def active_connection_count(self, match_id: str | None = None) -> int:
        async with self._lock:
            if match_id is not None:
                return len(self._connections.get(match_id, ()))
            return sum(len(subs) for subs in self._connections.values())

    async def active_match_ids(self) -> list[str]:
        async with self._lock:
            return [mid for mid, subs in self._connections.items() if subs]

    async def min_live_seq_by_match(self) -> dict[str, int]:
        """Return lowest last_enqueued_seq among active live clients per match."""
        result: dict[str, int] = {}
        async with self._lock:
            for mid, subs in self._connections.items():
                live_seqs = [
                    int(sub.last_enqueued_seq)
                    for sub in subs
                    if not sub.closed and not sub.is_replaying
                ]
                if live_seqs:
                    result[mid] = min(live_seqs)
                elif subs:
                    all_seqs = [int(sub.last_enqueued_seq) for sub in subs if not sub.closed]
                    if all_seqs:
                        result[mid] = min(all_seqs)
        return result

    async def register(self, websocket: WebSocket, match_id: str, since: int) -> ClientSubscription:
        """Register a client in buffering mode before querying DB replay."""
        sub = ClientSubscription(
            websocket=websocket,
            match_id=match_id,
            queue=asyncio.Queue(maxsize=self.max_queue_size),
            last_enqueued_seq=since,
            is_replaying=True,
        )

        async with self._lock:
            self._connections[match_id].add(sub)

        sub.writer_task = asyncio.create_task(
            self._writer_loop(sub),
            name=f"ws-writer-{match_id}",
        )
        return sub

    async def send_replay_chunk(
        self,
        sub: ClientSubscription,
        replay_events: list[dict[str, Any]],
        high_watermark: int,
    ) -> tuple[bool, int]:
        """Stream one bounded replay batch through the client's single writer queue."""
        for event in replay_events:
            if sub.closed:
                return False, high_watermark
            seq = int(event["seq"])
            if seq <= high_watermark:
                continue
            try:
                await asyncio.wait_for(
                    sub.queue.put(event),
                    timeout=self.send_timeout_seconds,
                )
                high_watermark = seq
            except (TimeoutError, asyncio.CancelledError):
                await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")
                return False, high_watermark

        return True, high_watermark

    async def finalize_replay_handoff(
        self,
        sub: ClientSubscription,
        high_watermark: int,
        had_replay_events: bool,
        gap_fetcher=None,
    ) -> bool:
        """Drain replay queue, recover any gap, and atomically transition to live streaming."""
        if had_replay_events:
            try:
                await asyncio.wait_for(sub.queue.join(), timeout=self.send_timeout_seconds)
            except TimeoutError:
                await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")
                return False

        if gap_fetcher is not None:
            async with self._lock:
                buffered_seqs = [int(item["seq"]) for item in sub.replay_buffer]
            has_gap = bool(buffered_seqs) and min(buffered_seqs) > high_watermark + 1
            if has_gap:
                try:
                    catchup_events = await asyncio.to_thread(gap_fetcher, sub.match_id, high_watermark)
                    ok, high_watermark = await self.send_replay_chunk(
                        sub,
                        catchup_events,
                        high_watermark,
                    )
                    if not ok:
                        return False
                    if catchup_events:
                        await asyncio.wait_for(sub.queue.join(), timeout=self.send_timeout_seconds)
                except (TimeoutError, asyncio.CancelledError):
                    await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")
                    return False

        slow_client = False
        async with self._lock:
            if sub.closed or sub not in self._connections.get(sub.match_id, ()):
                return False

            if sub.replay_buffer:
                buffered = sorted(sub.replay_buffer, key=lambda item: int(item["seq"]))
                sub.replay_buffer.clear()
                for event in buffered:
                    seq = int(event["seq"])
                    if seq <= high_watermark:
                        continue
                    try:
                        sub.queue.put_nowait(event)
                        high_watermark = seq
                    except asyncio.QueueFull:
                        slow_client = True
                        break

            sub.last_enqueued_seq = high_watermark
            sub.is_replaying = False

        if slow_client:
            await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")
            return False

        return True

    async def stream_replay_and_handoff(
        self,
        sub: ClientSubscription,
        replay_events: list[dict[str, Any]],
        gap_fetcher=None,
    ) -> bool:
        """Send historical replay with backpressure, then atomically drain buffered live events."""
        ok, high_watermark = await self.send_replay_chunk(
            sub,
            replay_events,
            sub.last_enqueued_seq,
        )
        if not ok:
            return False
        return await self.finalize_replay_handoff(
            sub,
            high_watermark,
            had_replay_events=bool(replay_events),
            gap_fetcher=gap_fetcher,
        )

    async def broadcast(self, match_id: str, event: dict[str, Any]) -> None:
        """Push a committed event to all subscribers for match_id without blocking."""
        seq = int(event["seq"])
        slow_clients: list[ClientSubscription] = []

        async with self._lock:
            subscribers = self._connections.get(match_id)
            if not subscribers:
                return

            for sub in list(subscribers):
                if sub.closed:
                    continue

                if sub.is_replaying:
                    if len(sub.replay_buffer) >= self.max_replay_buffer_size:
                        slow_clients.append(sub)
                    else:
                        sub.replay_buffer.append(event)
                    continue

                if seq <= sub.last_enqueued_seq:
                    continue

                try:
                    sub.queue.put_nowait(event)
                    sub.last_enqueued_seq = seq
                except asyncio.QueueFull:
                    slow_clients.append(sub)

        for sub in slow_clients:
            logger.info("Disconnecting slow WebSocket client on match_id=%s", match_id)
            await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")

    async def broadcast_notification(self, match_id: str, event: dict[str, Any]) -> None:
        """Push a non-ball notification (e.g. leaderboard_update) without altering ball seq."""
        slow_clients: list[ClientSubscription] = []

        async with self._lock:
            subscribers = self._connections.get(match_id)
            if not subscribers:
                return

            for sub in list(subscribers):
                if sub.closed or sub.is_replaying:
                    continue

                try:
                    sub.queue.put_nowait(event)
                except asyncio.QueueFull:
                    slow_clients.append(sub)

        for sub in slow_clients:
            logger.info("Disconnecting slow WebSocket client on match_id=%s", match_id)
            await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")

    async def disconnect(
        self,
        sub: ClientSubscription,
        code: int = 1000,
        reason: str = "Normal closure",
    ) -> None:
        """Unregister client, stop its single writer task, and close the socket."""
        async with self._lock:
            if sub.closed:
                return
            sub.closed = True
            subs = self._connections.get(sub.match_id)
            if subs is not None:
                subs.discard(sub)
                if not subs:
                    self._connections.pop(sub.match_id, None)
            sub.replay_buffer.clear()
            while not sub.queue.empty():
                try:
                    sub.queue.get_nowait()
                    sub.queue.task_done()
                except asyncio.QueueEmpty:
                    break

        current_task = asyncio.current_task()
        if sub.writer_task is not None and sub.writer_task is not current_task and not sub.writer_task.done():
            sub.writer_task.cancel()
            try:
                await sub.writer_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        try:
            await sub.websocket.close(code=code, reason=reason)
        except Exception:
            pass

    async def send_error_and_disconnect(
        self,
        sub: ClientSubscription,
        detail: str,
        code: int = 1008,
    ) -> None:
        """Send an error frame through the client's single writer, then close cleanly."""
        if not sub.closed:
            try:
                await asyncio.wait_for(
                    sub.queue.put({"type": "error", "detail": detail}),
                    timeout=min(1.5, self.send_timeout_seconds),
                )
                await asyncio.wait_for(
                    sub.queue.join(),
                    timeout=min(1.5, self.send_timeout_seconds),
                )
            except (TimeoutError, asyncio.CancelledError, Exception):
                pass
        await self.disconnect(sub, code=code, reason=detail)

    async def shutdown(self) -> None:
        """Gracefully close all active WebSocket connections on server shutdown."""
        async with self._lock:
            all_subs = [
                sub
                for subs in self._connections.values()
                for sub in subs
            ]

        for sub in all_subs:
            await self.disconnect(sub, code=1001, reason="Server shutting down")

    async def _writer_loop(self, sub: ClientSubscription) -> None:
        """Single writer task per WebSocket connection enforcing bounded send timeout."""
        try:
            while not sub.closed:
                from_queue = False
                try:
                    payload = await asyncio.wait_for(
                        sub.queue.get(),
                        timeout=self.heartbeat_seconds,
                    )
                    from_queue = True
                except TimeoutError:
                    payload = {"type": "heartbeat"}

                try:
                    await asyncio.wait_for(
                        sub.websocket.send_json(payload),
                        timeout=self.send_timeout_seconds,
                    )
                except TimeoutError:
                    logger.info("WebSocket send timeout on match_id=%s", sub.match_id)
                    await self.disconnect(sub, code=1008, reason="Slow consumer; reconnect with since")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await self.disconnect(sub, code=1001, reason="Connection closed")
                    return
                finally:
                    if from_queue:
                        sub.queue.task_done()
        except asyncio.CancelledError:
            raise
