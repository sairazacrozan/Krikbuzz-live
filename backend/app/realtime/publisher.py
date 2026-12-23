from abc import ABC, abstractmethod
import asyncio
import logging
from typing import Any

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
    async def close(self) -> None:
        """Clean up any background publisher resources on shutdown."""


class InMemoryEventPublisher(EventPublisher):
    """In-memory publisher enforcing per-match sequence order before broadcasting."""

    def __init__(
        self,
        manager: ConnectionManager,
        reorder_flush_delay_seconds: float = 0.15,
    ) -> None:
        self.manager = manager
        self.reorder_flush_delay_seconds = max(0.02, float(reorder_flush_delay_seconds))
        self._lock = asyncio.Lock()
        self._last_published_seq: dict[str, int] = {}
        self._pending: dict[str, dict[int, dict[str, Any]]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}

    async def publish_delivery(self, match_id: str, event: dict[str, Any]) -> None:
        seq = int(event["seq"])
        ready_to_broadcast: list[dict[str, Any]] = []

        async with self._lock:
            last_seq = self._last_published_seq.get(match_id)

            if last_seq is None or seq == last_seq + 1:
                self._last_published_seq[match_id] = seq
                ready_to_broadcast.append(event)
                ready_to_broadcast.extend(self._pop_consecutive_locked(match_id, seq))
            elif seq <= last_seq:
                # Duplicate or already-published delivery
                return
            else:
                # Concurrent publisher committed a higher seq slightly earlier; buffer briefly
                match_pending = self._pending.setdefault(match_id, {})
                match_pending[seq] = event
                self._schedule_flush_locked(match_id)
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

    async def _flush_after_delay(self, match_id: str) -> None:
        try:
            await asyncio.sleep(self.reorder_flush_delay_seconds)
            to_broadcast: list[dict[str, Any]] = []

            async with self._lock:
                self._flush_tasks.pop(match_id, None)
                match_pending = self._pending.pop(match_id, None)
                if match_pending:
                    for seq in sorted(match_pending.keys()):
                        to_broadcast.append(match_pending[seq])
                        self._last_published_seq[match_id] = max(
                            self._last_published_seq.get(match_id, 0),
                            seq,
                        )

            for item in to_broadcast:
                await self.manager.broadcast(match_id, item)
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
