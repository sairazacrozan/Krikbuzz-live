import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import time
import uuid

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.database import SessionLocal, engine as default_engine
from app.realtime.publisher import EventPublisher, publish_delivery_result
from app.seed import DEMO_MATCH_ID
from app.simulation.service import (
    DeliveryResult,
    ensure_demo_match_seeded,
    generate_next_delivery,
    release_simulator_lease,
)

logger = logging.getLogger(__name__)


class DemoMatchSimulator:
    """Background simulator lifecycle with database-backed lease ownership."""

    def __init__(
        self,
        session_factory: sessionmaker[Session] = SessionLocal,
        engine: Engine = default_engine,
        match_id: str = DEMO_MATCH_ID,
        interval_seconds: float = 2.0,
        lock_timeout_ms: int = 3000,
        statement_timeout_ms: int = 5000,
        lease_seconds: float = 10.0,
        publisher: EventPublisher | None = None,
        commentary_coordinator=None,
    ) -> None:
        self.session_factory = session_factory
        self.engine = engine
        self.match_id = match_id
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.lock_timeout_ms = lock_timeout_ms
        self.statement_timeout_ms = statement_timeout_ms
        self.lease_seconds = max(5.0, float(lease_seconds))
        self.publisher = publisher
        self.commentary_coordinator = commentary_coordinator

        self.owner_id = uuid.uuid4().hex
        self._seeded = False

        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._executor: ThreadPoolExecutor | None = None

        self.ticks_completed = 0
        self.last_error: str | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _release_ownership_sync(self) -> None:
        """Release the simulator ownership lease on shutdown."""
        with self.session_factory() as db:
            release_simulator_lease(
                db,
                match_id=self.match_id,
                owner_id=self.owner_id,
                lock_timeout_ms=self.lock_timeout_ms,
                statement_timeout_ms=self.statement_timeout_ms,
            )

    def run_once_sync(self) -> DeliveryResult | None:
        """Run one isolated synchronous simulation tick with a fresh DB session."""
        with self.session_factory() as db:
            if self.match_id == DEMO_MATCH_ID and not self._seeded:
                ensure_demo_match_seeded(db)
                self._seeded = True
            try:
                return generate_next_delivery(
                    db,
                    match_id=self.match_id,
                    lock_timeout_ms=self.lock_timeout_ms,
                    statement_timeout_ms=self.statement_timeout_ms,
                    owner_id=self.owner_id,
                    lease_seconds=self.lease_seconds,
                )
            except LookupError:
                self._seeded = False
                if self.match_id == DEMO_MATCH_ID:
                    ensure_demo_match_seeded(db)
                    self._seeded = True
                    return generate_next_delivery(
                        db,
                        match_id=self.match_id,
                        lock_timeout_ms=self.lock_timeout_ms,
                        statement_timeout_ms=self.statement_timeout_ms,
                        owner_id=self.owner_id,
                        lease_seconds=self.lease_seconds,
                    )
                raise

    async def _run_sim_blocking(self, fn):
        loop = asyncio.get_running_loop()
        if self._executor is not None:
            return await loop.run_in_executor(self._executor, fn)
        return await asyncio.to_thread(fn)

    async def _run_loop(self) -> None:
        consecutive_errors = 0

        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                tick_start = time.monotonic()

                try:
                    result = await self._run_sim_blocking(self.run_once_sync)
                    consecutive_errors = 0
                    self.last_error = None

                    if result is not None:
                        self.ticks_completed += 1
                        if self.publisher is not None:
                            await publish_delivery_result(self.publisher, result)
                        if self.commentary_coordinator is not None:
                            self.commentary_coordinator.enqueue_delivery(result)
                        sleep_for = max(
                            0.05,
                            self.interval_seconds - (time.monotonic() - tick_start),
                        )
                    else:
                        # Another worker holds the active lease; re-check periodically.
                        sleep_for = max(2.0, self.interval_seconds)

                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors += 1
                    self.last_error = str(exc)
                    logger.warning("Simulator tick failed (attempt %d): %s", consecutive_errors, exc)
                    sleep_for = min(10.0, 1.0 * (2 ** min(consecutive_errors - 1, 3)))

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_for)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        finally:
            try:
                await self._run_sim_blocking(self._release_ownership_sync)
            except Exception:
                pass

    async def start(self) -> None:
        """Start the background simulator task if not already running."""
        if self.is_running:
            return

        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix=f"sim-{self.match_id[:16]}",
            )
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(
            self._run_loop(),
            name=f"demo-simulator-{self.match_id}",
        )

    async def stop(self, timeout_seconds: float = 5.0) -> None:
        """Signal the simulator to stop and wait cleanly for shutdown."""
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

        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=False)
            self._executor = None
