import asyncio
from contextlib import contextmanager
import logging
import os
import weakref

from fastapi import APIRouter, Depends, FastAPI, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.core.dependencies import require_admin
from app.database import SessionLocal, engine, get_db
from app.models.ball import Ball
from app.models.match import Match
from app.models.user import User
from app.realtime.manager import ConnectionManager
from app.realtime.redis_publisher import RedisEventPublisher
from app.schemas.match import serialize_ws_ball_event

logger = logging.getLogger(__name__)

router = APIRouter(tags=["WebSocket"])

REPLAY_CHUNK_SIZE = 200
_REPLAY_SEMAPHORES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_replay_semaphore() -> asyncio.Semaphore:
    """Return a per-event-loop semaphore capping simultaneous WS DB checkouts."""
    loop = asyncio.get_running_loop()
    sem = _REPLAY_SEMAPHORES.get(loop)
    limit = max(1, int(settings.WS_REPLAY_DB_CONCURRENCY))
    if sem is None or getattr(sem, "_krikbuzz_limit", None) != limit:
        sem = asyncio.Semaphore(limit)
        sem._krikbuzz_limit = limit  # type: ignore[attr-defined]
        _REPLAY_SEMAPHORES[loop] = sem
    return sem


@contextmanager
def _open_db_session(app: FastAPI):
    """Open a short-lived DB session honoring test dependency_overrides if set."""
    override = app.dependency_overrides.get(get_db)
    if override is not None:
        gen = override()
        db = next(gen)
        try:
            yield db
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
    else:
        with SessionLocal() as db:
            yield db


def _load_match_and_replay_sync(
    app: FastAPI,
    match_id: str,
    since: int,
    statement_timeout_ms: int,
    limit: int | None = None,
) -> tuple[bool, list[dict]]:
    """Verify match existence and fetch persisted balls with seq > since in one DB session."""
    with _open_db_session(app) as db:
        dialect_name = db.bind.dialect.name if db.bind is not None else ""
        if dialect_name == "postgresql":
            db.execute(
                text("SELECT set_config('statement_timeout', :stmt_ms, true)"),
                {"stmt_ms": f"{max(100, int(statement_timeout_ms))}ms"},
            )

        row = db.execute(
            select(Match.id, Match.latest_seq).where(Match.id == match_id)
        ).first()
        if row is None:
            return False, []

        # Fast path: skip querying the balls table when client is already caught up.
        if int(row.latest_seq) <= since:
            return True, []

        stmt = (
            select(Ball)
            .where(Ball.match_id == match_id, Ball.seq > since)
            .order_by(Ball.seq.asc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)

        balls = db.scalars(stmt).all()

        # Historical replay preserves each ball's original snapshot (match=None).
        return True, [serialize_ws_ball_event(ball) for ball in balls]


def _parse_ws_params(websocket: WebSocket) -> tuple[str | None, int | None, str | None]:
    raw_match_id = websocket.query_params.get("matchId", "demo").strip()
    if not raw_match_id or len(raw_match_id) > 64:
        return None, None, "Invalid matchId parameter"

    raw_since = websocket.query_params.get("since", "0").strip()
    if not raw_since or not raw_since.isascii() or not raw_since.isdigit():
        return None, None, "Invalid since parameter"

    try:
        since = int(raw_since)
    except (ValueError, TypeError):
        return None, None, "Invalid since parameter"

    if since < 0 or since > 2_147_483_647:
        return None, None, "Invalid since parameter"

    return raw_match_id, since, None


async def _reject_ws(websocket: WebSocket, reason: str, code: int = 1008) -> None:
    await websocket.accept()
    try:
        await websocket.send_json({"type": "error", "detail": reason})
    except Exception:
        pass
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:
        pass


@router.websocket("/ws")
async def match_websocket(websocket: WebSocket):
    """Stream real-time cricket ball events with race-safe missed-ball replay."""
    match_id, since, validation_error = _parse_ws_params(websocket)
    if validation_error is not None or match_id is None or since is None:
        await _reject_ws(websocket, validation_error or "Invalid parameters")
        return

    manager: ConnectionManager | None = getattr(
        websocket.app.state,
        "connection_manager",
        None,
    )
    if manager is None:
        await _reject_ws(websocket, "Realtime service unavailable", code=1011)
        return

    await websocket.accept()
    sub = await manager.register(websocket, match_id=match_id, since=since)
    replay_semaphore = _get_replay_semaphore()

    try:
        high_watermark = since
        had_replay_events = False
        cursor = since

        while not sub.closed:
            try:
                async with replay_semaphore:
                    still_exists, chunk = await asyncio.to_thread(
                        _load_match_and_replay_sync,
                        websocket.app,
                        match_id,
                        cursor,
                        settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
                        REPLAY_CHUNK_SIZE,
                    )
            except SQLAlchemyError:
                logger.warning("Database error during WebSocket replay for matchId=%s", match_id)
                reason = "Service temporarily unavailable" if cursor == since else "Database error during replay"
                await manager.send_error_and_disconnect(sub, reason, code=1011)
                return

            if not still_exists:
                await manager.send_error_and_disconnect(sub, "Match not found", code=1008)
                return

            if not chunk:
                break

            had_replay_events = True
            ok, high_watermark = await manager.send_replay_chunk(
                sub,
                chunk,
                high_watermark,
            )
            if not ok:
                return

            cursor = high_watermark
            if len(chunk) < REPLAY_CHUNK_SIZE:
                break

        def _gap_fetcher(target_match_id: str, since_seq: int) -> list[dict]:
            _, events = _load_match_and_replay_sync(
                websocket.app,
                target_match_id,
                since_seq,
                settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
            )
            return events

        ready = await manager.finalize_replay_handoff(
            sub,
            high_watermark,
            had_replay_events=had_replay_events,
            gap_fetcher=_gap_fetcher,
        )
        if not ready:
            return

        while not sub.closed:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except SQLAlchemyError:
        logger.warning("Database error during WebSocket replay for matchId=%s", match_id)
        await manager.send_error_and_disconnect(sub, "Database error during replay", code=1011)
        return
    except Exception:
        logger.exception("Unexpected WebSocket error for matchId=%s", match_id)
    finally:
        await manager.disconnect(sub)


@router.get("/api/realtime/stats")
async def realtime_stats(
    request: Request,
    _current_user: User = Depends(require_admin),
):
    """Administrator-only runtime metrics for WebSocket, Redis, and DB pool monitoring."""
    manager: ConnectionManager | None = getattr(
        request.app.state,
        "connection_manager",
        None,
    )
    publisher = getattr(request.app.state, "publisher", None)
    simulator = getattr(request.app.state, "simulator", None)
    active_connections = await manager.active_connection_count() if manager is not None else 0
    pool = engine.pool
    redis_stats = publisher.stats() if isinstance(publisher, RedisEventPublisher) else None
    return {
        "server_pid": os.getpid(),
        "realtime_mode": "redis" if redis_stats is not None else "single_instance",
        "active_websocket_connections": active_connections,
        "ws_replay_db_concurrency": int(settings.WS_REPLAY_DB_CONCURRENCY),
        "simulator_running": bool(simulator and simulator.is_running),
        "simulator_owner_id": simulator.owner_id if simulator is not None else None,
        "redis": redis_stats,
        "db_pool_checked_out": pool.checkedout() if hasattr(pool, "checkedout") else None,
        "db_pool_size": pool.size() if hasattr(pool, "size") else None,
        "db_pool_overflow": pool.overflow() if hasattr(pool, "overflow") else None,
    }
