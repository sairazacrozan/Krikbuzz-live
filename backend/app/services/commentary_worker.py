import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
from typing import Callable

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import SessionLocal
from app.models.ball import Ball
from app.realtime.publisher import EventPublisher
from app.services.ai_cricket_service import (
    build_grounded_match_context,
    generate_ball_commentary,
    generate_innings_summary_text,
    snapshot_ball_for_commentary,
)
from app.services.gemini_client import GeminiClient, build_gemini_client

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CommentaryJob:
    match_id: str
    seq: int
    ball_snapshot: dict
    summary_scope: tuple[int, int] | None = None


class AICommentaryCoordinator:
    """Bounded async background queue for AI ball commentary & innings summaries.

    - Enqueueing never blocks the cricket simulator (`put_nowait`, drops oldest on full).
    - Background requests run at low priority in `asyncio.to_thread` so Gemini
      latency or quota exhaustion never delays ball generation or chat moderation.
    """

    def __init__(
        self,
        publisher: EventPublisher,
        session_factory: sessionmaker[Session] = SessionLocal,
        client_factory: Callable[[], GeminiClient | None] | None = None,
        max_queue_size: int = 12,
        summary_cache_limit: int = 32,
    ) -> None:
        self.publisher = publisher
        self.session_factory = session_factory
        self.client_factory = client_factory or (lambda: build_gemini_client(settings))
        self.max_queue_size = max(2, int(max_queue_size))
        self.summary_cache_limit = max(4, int(summary_cache_limit))

        self._queue: asyncio.Queue[_CommentaryJob] | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._summary_cache: OrderedDict[tuple[str, int, int], dict] = OrderedDict()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def get_cached_summary(
        self,
        match_id: str,
        match_cycle_id: int,
        innings: int,
    ) -> dict | None:
        return self._summary_cache.get((match_id, match_cycle_id, innings))

    def cache_summary(
        self,
        match_id: str,
        match_cycle_id: int,
        innings: int,
        payload: dict,
    ) -> None:
        key = (match_id, match_cycle_id, innings)
        self._summary_cache[key] = payload
        self._summary_cache.move_to_end(key)
        while len(self._summary_cache) > self.summary_cache_limit:
            self._summary_cache.popitem(last=False)

    def enqueue_delivery(self, result) -> bool:
        """Non-blocking enqueue after commit; returns False if worker stopped or dropped."""
        if not self.is_running or self._queue is None:
            return False

        ball = result.ball
        match = result.match
        summary_scope: tuple[int, int] | None = None
        if result.scoring_summary is not None and result.scoring_summary.innings_completed:
            summary_scope = (ball.match_cycle_id, ball.innings)

        job = _CommentaryJob(
            match_id=ball.match_id,
            seq=ball.seq,
            ball_snapshot=snapshot_ball_for_commentary(ball, match),
            summary_scope=summary_scope,
        )

        # Keep queue bounded; drop oldest pending job (unless it carries innings summary).
        if self._queue.full():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                pass

        try:
            self._queue.put_nowait(job)
            return True
        except asyncio.QueueFull:
            return False

    def _persist_ball_commentary_sync(self, match_id: str, seq: int, commentary: str) -> None:
        with self.session_factory() as db:
            db.execute(
                update(Ball)
                .where(
                    Ball.match_id == match_id,
                    Ball.seq == seq,
                    Ball.commentary.is_(None),
                )
                .values(commentary=commentary)
            )
            db.commit()

    def _build_and_summarize_innings_sync(
        self,
        match_id: str,
        match_cycle_id: int,
        innings: int,
        client: GeminiClient | None,
    ) -> tuple[str, str, dict]:
        with self.session_factory() as db:
            context = build_grounded_match_context(
                db,
                match_id=match_id,
                match_cycle_id=match_cycle_id,
                innings_filter=innings,
            )
        summary_text, source = generate_innings_summary_text(context, innings, client)
        return summary_text, source, context

    async def _process_job(self, job: _CommentaryJob) -> None:
        client = self.client_factory()
        commentary, source = await asyncio.to_thread(
            generate_ball_commentary,
            job.ball_snapshot,
            client,
        )
        try:
            await asyncio.to_thread(
                self._persist_ball_commentary_sync,
                job.match_id,
                job.seq,
                commentary,
            )
        except Exception:
            logger.warning(
                "Failed persisting ball commentary for match_id=%s seq=%s",
                job.match_id,
                job.seq,
            )

        await self.publisher.publish_event(
            job.match_id,
            {
                "type": "commentary_update",
                "match_id": job.match_id,
                "seq": job.seq,
                "commentary": commentary,
                "source": source,
            },
        )

        if job.summary_scope is not None:
            cycle_id, innings = job.summary_scope
            try:
                summary_text, summary_src, context = await asyncio.to_thread(
                    self._build_and_summarize_innings_sync,
                    job.match_id,
                    cycle_id,
                    innings,
                    client,
                )
                self.cache_summary(
                    job.match_id,
                    cycle_id,
                    innings,
                    {"summary": summary_text, "source": summary_src, "stats_snapshot": context},
                )
                await self.publisher.publish_event(
                    job.match_id,
                    {
                        "type": "innings_summary",
                        "match_id": job.match_id,
                        "match_cycle_id": cycle_id,
                        "innings": innings,
                        "summary": summary_text,
                        "source": summary_src,
                    },
                )
            except Exception:
                logger.warning(
                    "Failed generating innings summary for match_id=%s cycle=%s innings=%s",
                    job.match_id,
                    cycle_id,
                    innings,
                )

    async def _run_loop(self) -> None:
        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                assert self._queue is not None
                try:
                    job = await asyncio.wait_for(self._queue.get(), timeout=0.5)
                except TimeoutError:
                    continue

                try:
                    await self._process_job(job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Commentary worker job failed (%s)", type(exc).__name__)
                finally:
                    self._queue.task_done()
        except asyncio.CancelledError:
            raise

    async def start(self) -> None:
        if self.is_running:
            return
        self._queue = asyncio.Queue(maxsize=self.max_queue_size)
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop(), name="ai-commentary-worker")

    async def stop(self, timeout_seconds: float = 3.0) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=timeout_seconds)
            except TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
            finally:
                self._task = None
