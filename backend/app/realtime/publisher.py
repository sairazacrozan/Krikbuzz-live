from abc import ABC, abstractmethod
import asyncio
import logging
from typing import Any, Callable

from app.realtime.manager import ConnectionManager

logger = logging.getLogger(__name__)


class EventPublisher(ABC):
    """Abstraction for post-commit real-time match event broadcasting.

    Single-process deployments use InMemoryEventPublisher -> ConnectionManager.
    Multi-instance deployments can swap in a RedisPubSubEventPublisher without
    changing the simulation service, REST router, or WebSocket replay protocol.
    """

    @abstractmethod
    async def publish_delivery(self, match_id: str, event: dict[str, Any]) -> None:
        """Publish a committed delivery event for match_id."""

    @abstractmethod
    async def publish_event(self, match_id: str, event: dict[str, Any]) -> None:
        """Publish a non-ball notification event (e.g., leaderboard_update) for match_id."""

    @abstractmethod
    async def close(self) -> None:
        """Clean up any background publisher resources on shutdown."""


class InMemoryEventPublisher(EventPublisher):
    """In-memory publisher enforcing per-match sequence order before broadcasting."""

    def __init__(
        self,
        manager: ConnectionManager,
        reorder_flush_delay_seconds: float = 0.15,
        replay_fetcher: Callable[[str, int], list[dict[str, Any]]] | None = None,
        max_pending_per_match: int = 512,
    ) -> None:
        self.manager = manager
        self.reorder_flush_delay_seconds = max(0.02, float(reorder_flush_delay_seconds))
        self.replay_fetcher = replay_fetcher
        self.max_pending_per_match = max(16, int(max_pending_per_match))
        self._lock = asyncio.Lock()
        self._last_published_seq: dict[str, int] = {}
        self._pending: dict[str, dict[int, dict[str, Any]]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}

    def get_last_published_seq(self, match_id: str) -> int | None:
        return self._last_published_seq.get(match_id)

    async def publish_delivery(self, match_id: str, event: dict[str, Any]) -> None:
        seq = int(event["seq"])
        ready_to_broadcast: list[dict[str, Any]] = []
        overflow_triggered = False

        async with self._lock:
            last_seq = self._last_published_seq.get(match_id)

            if last_seq is None or seq == last_seq + 1:
                self._last_published_seq[match_id] = seq
                ready_to_broadcast.append(event)
                ready_to_broadcast.extend(self._pop_consecutive_locked(match_id, seq))
            elif seq <= last_seq:
                # Duplicate or already-published/DB-recovered delivery
                return
            else:
                # Concurrent publisher committed a higher seq slightly earlier; buffer briefly
                match_pending = self._pending.setdefault(match_id, {})
                match_pending[seq] = event
                if len(match_pending) >= self.max_pending_per_match:
                    overflow_triggered = True
                else:
                    self._schedule_flush_locked(match_id)
                    return

        if overflow_triggered:
            await self._recover_and_flush_now(match_id)
            return

        for item in ready_to_broadcast:
            await self.manager.broadcast(match_id, item)

    def _pop_consecutive_locked(self, match_id: str, current_seq: int) -> list[dict[str, Any]]:
        match_pending = self._pending.get(match_id)
        if not match_pending:
            return []

        flushed: list[dict[str, Any]] = []
        next_seq = current_seq + 1
        while next_seq in match_pending:
            flushed.append(match_pending.pop(next_seq))
            self._last_published_seq[match_id] = next_seq
            next_seq += 1

        if not match_pending:
            self._pending.pop(match_id, None)
            task = self._flush_tasks.pop(match_id, None)
            if task is not None and not task.done():
                task.cancel()

        return flushed

    def _schedule_flush_locked(self, match_id: str) -> None:
        existing = self._flush_tasks.get(match_id)
        if existing is not None and not existing.done():
            return

        self._flush_tasks[match_id] = asyncio.create_task(
            self._flush_after_delay(match_id),
            name=f"ws-reorder-flush-{match_id}",
        )

    async def _recover_and_flush_now(self, match_id: str) -> None:
        async with self._lock:
            since_seq = self._last_published_seq.get(match_id, 0)
            existing_task = self._flush_tasks.pop(match_id, None)
        if existing_task is not None and not existing_task.done() and existing_task is not asyncio.current_task():
            existing_task.cancel()

        recovered: list[dict[str, Any]] = []
        if self.replay_fetcher is not None:
            try:
                recovered = await asyncio.to_thread(
                    self.replay_fetcher,
                    match_id,
                    since_seq,
                )
            except Exception:
                logger.warning(
                    "Failed DB gap recovery during reorder flush for match_id=%s",
                    match_id,
                )

        to_broadcast: list[dict[str, Any]] = []

        async with self._lock:
            match_pending = self._pending.pop(match_id, None) or {}
            current_last = self._last_published_seq.get(match_id, 0)

            merged: dict[int, dict[str, Any]] = {}
            for item in recovered:
                item_seq = int(item["seq"])
                if item_seq > current_last:
                    merged[item_seq] = item
            for item_seq, item in match_pending.items():
                if item_seq > current_last:
                    merged.setdefault(item_seq, item)

            for seq in sorted(merged.keys()):
                to_broadcast.append(merged[seq])
                self._last_published_seq[match_id] = max(
                    self._last_published_seq.get(match_id, 0),
                    seq,
                )

        for item in to_broadcast:
            await self.manager.broadcast(match_id, item)

    async def publish_event(self, match_id: str, event: dict[str, Any]) -> None:
        """Broadcast a lightweight notification without touching ball reorder buffers."""
        await self.manager.broadcast_notification(match_id, event)

    async def _flush_after_delay(self, match_id: str) -> None:
        try:
            await asyncio.sleep(self.reorder_flush_delay_seconds)
            async with self._lock:
                self._flush_tasks.pop(match_id, None)
            await self._recover_and_flush_now(match_id)
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        async with self._lock:
            tasks = list(self._flush_tasks.values())
            self._flush_tasks.clear()
            self._pending.clear()

        for task in tasks:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass


async def publish_delivery_result(publisher: EventPublisher, result: Any) -> None:
    """Publish the committed ball event followed by any leaderboard update notifications."""
    from app.schemas.leaderboard import build_leaderboard_update_events
    from app.schemas.match import serialize_ws_ball_event

    match_id = result.ball.match_id
    ws_event = serialize_ws_ball_event(
        result.ball,
        match=result.match,
        committed_at=result.committed_at,
    )
    await publisher.publish_delivery(match_id, ws_event)

    for notification in build_leaderboard_update_events(result):
        await publisher.publish_event(match_id, notification)
