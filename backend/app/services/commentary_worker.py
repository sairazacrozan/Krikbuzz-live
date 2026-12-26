import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any, Callable
import uuid

from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import SessionLocal
from app.models.ball import Ball
from app.models.innings_summary import InningsSummary
from app.models.match import Match
from app.realtime.publisher import EventPublisher
from app.services.ai_cricket_service import (
    build_grounded_match_context,
    generate_ball_commentary,
    generate_factual_ball_commentary,
    generate_innings_summary_text,
    is_key_commentary_moment,
    snapshot_ball_for_commentary,
)
from app.services.gemini_client import (
    GeminiClient,
    RedisDistributedQuotaCoordinator,
    SharedGeminiQuotaCoordinator,
    build_commentary_client,
    build_gemini_client,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _CommentaryJob:
    match_id: str
    seq: int
    ball_snapshot: dict
    summary_scope: tuple[int, int] | None = None


def persist_innings_summary_record(
    db: Session,
    *,
    match_id: str,
    match_cycle_id: int,
    innings: int,
    summary: str,
    source: str,
    stats_snapshot: dict,
) -> InningsSummary:
    """Persist or upgrade an innings summary (never downgrades an existing AI summary)."""
    existing = db.scalar(
        select(InningsSummary).where(
            InningsSummary.match_id == match_id,
            InningsSummary.match_cycle_id == match_cycle_id,
            InningsSummary.innings == innings,
        )
    )
    snapshot_json = json.dumps(stats_snapshot)

    if existing is not None:
        if existing.source == "ai" and source != "ai":
            return existing
        existing.summary = summary
        existing.source = source
        existing.stats_snapshot_json = snapshot_json
        db.commit()
        db.refresh(existing)
        return existing

    row = InningsSummary(
        match_id=match_id,
        match_cycle_id=match_cycle_id,
        innings=innings,
        summary=summary,
        source=source,
        stats_snapshot_json=snapshot_json,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


class AICommentaryCoordinator:
    """Bounded async background queue for AI ball commentary & persistent summaries.

    - Every committed ball already starts with deterministic factual commentary and
      `commentary_source='pending'`.
    - Conditional DB updates (`WHERE commentary_source = 'pending'`) prevent delayed
      or duplicate background writes from overwriting settled commentary.
    - Overflow drops never silently lose state: dropped balls finalize cleanly to
      `'fallback'` and preserve any pending `summary_scope` jobs.
    - Startup recovery resolves unfinished `'pending'` balls left by restarts.
    """

    def __init__(
        self,
        publisher: EventPublisher,
        session_factory: sessionmaker[Session] = SessionLocal,
        client_factory: Callable[[], GeminiClient | None] | None = None,
        max_queue_size: int = 12,
        summary_cache_limit: int = 32,
        redis_client: Any = None,
        lock_key_prefix: str = "krikbuzz",
        lock_ttl_seconds: int = 20,
        startup_recovery_min_age_seconds: float = 0.0,
        instance_id: str | None = None,
    ) -> None:
        self.publisher = publisher
        self.session_factory = session_factory
        self.redis_client = redis_client
        self.lock_key_prefix = (lock_key_prefix or "krikbuzz").strip().rstrip(":")
        self.commentary_quota: SharedGeminiQuotaCoordinator | None = None
        if client_factory is not None:
            self.client_factory = client_factory
            self.summary_client_factory = client_factory
        else:
            if (settings.COMMENTARY_PROVIDER or "gemini").strip().lower() != "gemini" or (
                settings.COMMENTARY_API_KEY or ""
            ).strip():
                if redis_client is not None:
                    self.commentary_quota = RedisDistributedQuotaCoordinator(
                        redis_client,
                        key_prefix=self.lock_key_prefix,
                        scope="commentary",
                        background_rpm_limit=max(1, int(settings.COMMENTARY_RPM_LIMIT)),
                        background_rpd_limit=max(0, int(settings.COMMENTARY_DAILY_LIMIT)),
                        cooldown_seconds=15.0,
                        daily_cooldown_seconds=300.0,
                    )
                else:
                    self.commentary_quota = SharedGeminiQuotaCoordinator(
                        max_concurrent=4,
                        background_rpm_limit=max(1, int(settings.COMMENTARY_RPM_LIMIT)),
                        background_rpd_limit=max(0, int(settings.COMMENTARY_DAILY_LIMIT)),
                        cooldown_seconds=15.0,
                        daily_cooldown_seconds=300.0,
                    )
            self.client_factory = lambda: build_commentary_client(
                settings, quota_coordinator=self.commentary_quota
            )
            self.summary_client_factory = (
                lambda: build_gemini_client(settings)
                or build_commentary_client(settings, quota_coordinator=self.commentary_quota)
            )
        self.max_queue_size = max(2, int(max_queue_size))
        self.summary_cache_limit = max(4, int(summary_cache_limit))
        self.lock_ttl_seconds = max(5, int(lock_ttl_seconds))
        self.startup_recovery_min_age_seconds = max(0.0, float(startup_recovery_min_age_seconds))
        self.instance_id = instance_id or uuid.uuid4().hex

        self._queue: asyncio.Queue[_CommentaryJob] | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._summary_cache: OrderedDict[tuple[str, int, int], dict] = OrderedDict()
        self.dropped_overflow_count = 0
        self.skipped_locked_jobs = 0

    def _ball_lock_key(self, match_id: str, seq: int) -> str:
        return f"{self.lock_key_prefix}:ai:commentary:{match_id}:{seq}"

    def _summary_lock_key(self, match_id: str, match_cycle_id: int, innings: int) -> str:
        return f"{self.lock_key_prefix}:ai:summary:{match_id}:{match_cycle_id}:{innings}"

    def _try_acquire_distributed_lock(self, key: str) -> bool:
        if self.redis_client is None:
            return True
        try:
            acquired = self.redis_client.set(
                key,
                self.instance_id,
                nx=True,
                ex=self.lock_ttl_seconds,
            )
            return bool(acquired)
        except (RedisError, OSError, TimeoutError) as exc:
            logger.warning(
                "Skipping background AI job due to Redis lock error key=%s (%s)",
                key,
                type(exc).__name__,
            )
            return False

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
        existing = self._summary_cache.get(key)
        if existing is not None and existing.get("source") == "ai" and payload.get("source") != "ai":
            return
        self._summary_cache[key] = payload
        self._summary_cache.move_to_end(key)
        while len(self._summary_cache) > self.summary_cache_limit:
            self._summary_cache.popitem(last=False)

    def _finalize_as_fallback_sync(self, match_id: str, seq: int) -> None:
        with self.session_factory() as db:
            db.execute(
                update(Ball)
                .where(
                    Ball.match_id == match_id,
                    Ball.seq == seq,
                    Ball.commentary_source == "pending",
                )
                .values(commentary_source="fallback")
            )
            db.commit()

    def recover_unfinished_commentary_sync(
        self,
        batch_limit: int = 25,
        min_age_seconds: float | None = None,
    ) -> int:
        """Finalize stale 'pending' balls cleanly to 'fallback' without clobbering active workers."""
        effective_min_age = (
            self.startup_recovery_min_age_seconds
            if min_age_seconds is None
            else max(0.0, float(min_age_seconds))
        )
        now_utc = datetime.now(timezone.utc)
        limit_rows = max(1, int(batch_limit))
        fetch_limit = limit_rows * 2 if effective_min_age > 0 else limit_rows

        with self.session_factory() as db:
            pending_rows = db.execute(
                select(Ball, Match)
                .join(Match, Match.id == Ball.match_id)
                .where(Ball.commentary_source == "pending")
                .order_by(Ball.seq.desc())
                .limit(fetch_limit)
            ).all()
            if not pending_rows:
                return 0

            recovered = 0
            for ball, match in pending_rows:
                if recovered >= limit_rows:
                    break
                if effective_min_age > 0 and ball.created_at is not None:
                    created = (
                        ball.created_at
                        if ball.created_at.tzinfo is not None
                        else ball.created_at.replace(tzinfo=timezone.utc)
                    )
                    if (now_utc - created).total_seconds() < effective_min_age:
                        continue

                if self.redis_client is not None:
                    lock_key = self._ball_lock_key(ball.match_id, ball.seq)
                    if not self._try_acquire_distributed_lock(lock_key):
                        continue

                factual = ball.commentary or generate_factual_ball_commentary(
                    snapshot_ball_for_commentary(ball, match)
                )
                res = db.execute(
                    update(Ball)
                    .where(
                        Ball.match_id == ball.match_id,
                        Ball.seq == ball.seq,
                        Ball.commentary_source == "pending",
                    )
                    .values(commentary=factual, commentary_source="fallback")
                )
                if res.rowcount and res.rowcount > 0:
                    recovered += int(res.rowcount)
            db.commit()
            return recovered

    def enqueue_delivery(self, result) -> bool:
        """Non-blocking enqueue after commit; preserves summary jobs on overflow."""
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

        if self._queue.full():
            try:
                evicted = self._queue.get_nowait()
                self._queue.task_done()
                if evicted.summary_scope is not None and summary_scope is None:
                    # Keep summary jobs rather than discarding innings-summary generation
                    self._queue.put_nowait(evicted)
                    self.dropped_overflow_count += 1
                    logger.warning(
                        "Commentary queue full; kept innings summary and finalized ball seq=%s as fallback",
                        ball.seq,
                    )
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(
                            asyncio.to_thread(
                                self._finalize_as_fallback_sync,
                                ball.match_id,
                                ball.seq,
                            )
                        )
                    except RuntimeError:
                        pass
                    return False

                self.dropped_overflow_count += 1
                logger.warning(
                    "Commentary queue overflow; finalized ball seq=%s as factual fallback",
                    evicted.seq,
                )
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(
                        asyncio.to_thread(
                            self._finalize_as_fallback_sync,
                            evicted.match_id,
                            evicted.seq,
                        )
                    )
                except RuntimeError:
                    pass
            except asyncio.QueueEmpty:
                pass

        try:
            self._queue.put_nowait(job)
            return True
        except asyncio.QueueFull:
            return False

    def _persist_ball_commentary_sync(
        self,
        match_id: str,
        seq: int,
        commentary: str,
        source: str,
    ) -> bool:
        """Persist only if ball commentary is still 'pending' (prevents stale overwrites)."""
        with self.session_factory() as db:
            res = db.execute(
                update(Ball)
                .where(
                    Ball.match_id == match_id,
                    Ball.seq == seq,
                    Ball.commentary_source == "pending",
                )
                .values(commentary=commentary, commentary_source=source)
            )
            db.commit()
            return bool(res.rowcount and res.rowcount > 0)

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
        with self.session_factory() as db:
            persist_innings_summary_record(
                db,
                match_id=match_id,
                match_cycle_id=match_cycle_id,
                innings=innings,
                summary=summary_text,
                source=source,
                stats_snapshot=context,
            )
        return summary_text, source, context

    async def _process_job(self, job: _CommentaryJob) -> None:
        ball_lock_ok = await asyncio.to_thread(
            self._try_acquire_distributed_lock,
            self._ball_lock_key(job.match_id, job.seq),
        )
        client = self.client_factory()

        if ball_lock_ok:
            if not settings.AI_BALL_COMMENTARY_ENABLED or not is_key_commentary_moment(
                job.ball_snapshot, settings.COMMENTARY_MODE
            ):
                commentary = generate_factual_ball_commentary(job.ball_snapshot)
                source = "fallback"
            else:
                commentary, source = await asyncio.to_thread(
                    generate_ball_commentary,
                    job.ball_snapshot,
                    client,
                )
            updated = True
            try:
                updated = await asyncio.to_thread(
                    self._persist_ball_commentary_sync,
                    job.match_id,
                    job.seq,
                    commentary,
                    source,
                )
            except Exception:
                logger.warning(
                    "Failed persisting ball commentary for match_id=%s seq=%s",
                    job.match_id,
                    job.seq,
                )

            if updated:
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
        else:
            self.skipped_locked_jobs += 1

        if job.summary_scope is not None:
            cycle_id, innings = job.summary_scope
            summary_lock_ok = await asyncio.to_thread(
                self._try_acquire_distributed_lock,
                self._summary_lock_key(job.match_id, cycle_id, innings),
            )
            if not summary_lock_ok:
                self.skipped_locked_jobs += 1
                return
            try:
                summary_client = self.summary_client_factory() if settings.AI_INNINGS_SUMMARY_ENABLED else None
                summary_text, summary_src, context = await asyncio.to_thread(
                    self._build_and_summarize_innings_sync,
                    job.match_id,
                    cycle_id,
                    innings,
                    summary_client,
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
        try:
            await asyncio.to_thread(self.recover_unfinished_commentary_sync)
        except Exception:
            logger.warning("Unable to recover pending commentary on startup")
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
