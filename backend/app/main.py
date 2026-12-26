
import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from app.config import settings
from app.database import SessionLocal, engine
from app.models.ball import Ball
from app.models.match import Match
from app.realtime import ConnectionManager, InMemoryEventPublisher, RedisEventPublisher
from app.realtime.redis_client import create_sync_redis_client, sanitize_redis_url
from app.routers.ai import router as ai_router
from app.routers.auth import router as auth_router
from app.routers.chat import router as chat_router
from app.routers.leaderboard import router as leaderboard_router
from app.routers.matches import router as matches_router
from app.routers.predictions import router as predictions_router
from app.routers.ws import _open_db_session, router as ws_router
from app.schemas.match import serialize_ws_ball_event
from app.seed import seed_demo_match
from app.services.commentary_worker import AICommentaryCoordinator
from app.services.gemini_client import (
    RedisDistributedQuotaCoordinator,
    set_shared_quota_coordinator,
)
from app.services.rate_limiter import RedisSlidingWindowRateLimiter, RollingWindowRateLimiter
from app.simulation.worker import DemoMatchSimulator

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    level = logging.DEBUG if settings.DEBUG else logging.INFO
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )
    else:
        root_logger.setLevel(level)


_configure_logging()


def _seed_demo_sync() -> None:
    with SessionLocal() as db:
        seed_demo_match(db)


def _fetch_committed_gap_events_sync(match_id: str, since_seq: int) -> list[dict]:
    """Recover committed deliveries from DB when publisher detects a sequence gap."""
    with _open_db_session(app) as db:
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            db.execute(
                text("SELECT set_config('statement_timeout', :stmt_ms, true)"),
                {"stmt_ms": f"{max(100, int(settings.SIMULATOR_STATEMENT_TIMEOUT_MS))}ms"},
            )
        match = db.get(Match, match_id)
        balls = db.scalars(
            select(Ball)
            .where(Ball.match_id == match_id, Ball.seq > since_seq)
            .order_by(Ball.seq.asc())
        ).all()
        if not balls:
            return []
        last_seq = balls[-1].seq
        return [
            serialize_ws_ball_event(
                ball,
                match=match if (match is not None and ball.seq == last_seq) else None,
            )
            for ball in balls
        ]


connection_manager = ConnectionManager()
event_publisher = InMemoryEventPublisher(
    connection_manager,
    replay_fetcher=_fetch_committed_gap_events_sync,
)
commentary_coordinator = AICommentaryCoordinator(
    publisher=event_publisher,
    session_factory=SessionLocal,
)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Manage demo match seeding, simulator, Redis/in-memory realtime hub, and AI workers."""
    for warning in settings.check_production_warnings():
        logger.warning("Configuration advisory: %s", warning)

    redis_url = settings.validate_redis_configuration()
    redis_sync_client = None
    active_publisher = event_publisher
    active_coordinator = commentary_coordinator

    application.state.connection_manager = connection_manager
    application.state.event_loop = asyncio.get_running_loop()

    if redis_url is not None:
        try:
            redis_sync_client = create_sync_redis_client(
                redis_url,
                socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
                tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
            )
            await asyncio.to_thread(redis_sync_client.ping)
        except Exception as exc:
            if redis_sync_client is not None:
                try:
                    redis_sync_client.close()
                except Exception:
                    pass
            raise RuntimeError(
                f"REDIS_ENABLED=true but Redis ping failed ({sanitize_redis_url(redis_url)}): {type(exc).__name__}"
            ) from exc

        active_publisher = RedisEventPublisher(
            connection_manager,
            redis_url=redis_url,
            channel_prefix=settings.REDIS_CHANNEL_PREFIX,
            replay_fetcher=_fetch_committed_gap_events_sync,
            socket_timeout_seconds=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
            connect_timeout_seconds=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
            reconnect_initial_seconds=settings.REDIS_RECONNECT_INITIAL_SECONDS,
            reconnect_max_seconds=settings.REDIS_RECONNECT_MAX_SECONDS,
            publish_timeout_seconds=settings.REDIS_PUBLISH_TIMEOUT_SECONDS,
            catchup_interval_seconds=settings.REDIS_CATCHUP_INTERVAL_SECONDS,
            tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
        )
        try:
            await active_publisher.start()
        except Exception:
            try:
                redis_sync_client.close()
            except Exception:
                pass
            raise

        application.state.chat_rate_limiter = RedisSlidingWindowRateLimiter(
            redis_sync_client,
            max_attempts=settings.CHAT_RATE_LIMIT_MAX_ATTEMPTS,
            window_seconds=settings.CHAT_RATE_LIMIT_WINDOW_SECONDS,
            scope="chat",
            key_prefix=settings.REDIS_CHANNEL_PREFIX,
        )
        application.state.ask_rate_limiter = RedisSlidingWindowRateLimiter(
            redis_sync_client,
            max_attempts=settings.ASK_RATE_LIMIT_MAX_ATTEMPTS,
            window_seconds=settings.ASK_RATE_LIMIT_WINDOW_SECONDS,
            scope="ask",
            key_prefix=settings.REDIS_CHANNEL_PREFIX,
        )
        set_shared_quota_coordinator(
            RedisDistributedQuotaCoordinator(
                redis_sync_client,
                key_prefix=settings.REDIS_CHANNEL_PREFIX,
                background_rpm_limit=settings.GEMINI_DISTRIBUTED_BACKGROUND_RPM,
                daily_cooldown_seconds=settings.AI_DAILY_QUOTA_COOLDOWN_SECONDS,
            )
        )
        active_coordinator = AICommentaryCoordinator(
            publisher=active_publisher,
            session_factory=SessionLocal,
            redis_client=redis_sync_client,
            lock_key_prefix=settings.REDIS_CHANNEL_PREFIX,
            lock_ttl_seconds=settings.REDIS_COMMENTARY_LOCK_TTL_SECONDS,
            startup_recovery_min_age_seconds=max(20.0, float(settings.REDIS_COMMENTARY_LOCK_TTL_SECONDS)),
            instance_id=active_publisher.instance_id,
        )
        logger.info(
            "Realtime mode: distributed Redis Pub/Sub (%s, prefix=%s)",
            sanitize_redis_url(redis_url),
            settings.REDIS_CHANNEL_PREFIX,
        )
    else:
        application.state.chat_rate_limiter = RollingWindowRateLimiter(
            max_attempts=settings.CHAT_RATE_LIMIT_MAX_ATTEMPTS,
            window_seconds=settings.CHAT_RATE_LIMIT_WINDOW_SECONDS,
        )
        application.state.ask_rate_limiter = RollingWindowRateLimiter(
            max_attempts=settings.ASK_RATE_LIMIT_MAX_ATTEMPTS,
            window_seconds=settings.ASK_RATE_LIMIT_WINDOW_SECONDS,
        )
        set_shared_quota_coordinator(None)
        logger.info(
            "Realtime mode: single-instance in-memory (REDIS_ENABLED=false; multi-instance fanout disabled)"
        )

    application.state.publisher = active_publisher
    application.state.commentary_coordinator = active_coordinator
    application.state.redis_sync_client = redis_sync_client

    simulator = DemoMatchSimulator(
        session_factory=SessionLocal,
        engine=engine,
        match_id=settings.SIMULATOR_MATCH_ID,
        interval_seconds=settings.SIMULATOR_INTERVAL_SECONDS,
        lock_timeout_ms=settings.SIMULATOR_LOCK_TIMEOUT_MS,
        statement_timeout_ms=settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
        publisher=active_publisher,
        commentary_coordinator=active_coordinator,
    )
    application.state.simulator = simulator

    await active_coordinator.start()

    if settings.SIMULATOR_ENABLED:
        if settings.SIMULATOR_MATCH_ID == "demo":
            await asyncio.to_thread(_seed_demo_sync)
        await simulator.start()

    try:
        yield
    finally:
        await simulator.stop()
        await active_coordinator.stop()
        await active_publisher.close()
        await connection_manager.shutdown()
        set_shared_quota_coordinator(None)
        if redis_sync_client is not None:
            try:
                redis_sync_client.close()
            except Exception:
                pass
        application.state.redis_sync_client = None


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    debug=settings.DEBUG,
    lifespan=lifespan,
)


app.state.connection_manager = connection_manager
app.state.publisher = event_publisher
app.state.commentary_coordinator = commentary_coordinator


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)


app.include_router(auth_router)
app.include_router(matches_router)
app.include_router(predictions_router)
app.include_router(leaderboard_router)
app.include_router(chat_router)
app.include_router(ai_router)
app.include_router(ws_router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/realtime/health")
def realtime_health():
    """Lightweight realtime readiness status without exposing credentials."""
    publisher = getattr(app.state, "publisher", None)
    simulator = getattr(app.state, "simulator", None)
    is_redis = isinstance(publisher, RedisEventPublisher)
    redis_connected = publisher.is_connected if is_redis else None
    subscriber_running = publisher.is_subscriber_running if is_redis else None
    healthy = (not is_redis) or bool(redis_connected and subscriber_running)

    payload = {
        "status": "ok" if healthy else "degraded",
        "mode": "redis" if is_redis else "single_instance",
        "redis_enabled": bool(settings.REDIS_ENABLED),
        "redis_connected": redis_connected,
        "subscriber_running": subscriber_running,
        "simulator_running": bool(simulator and simulator.is_running),
    }
    return JSONResponse(status_code=200 if healthy else 503, content=payload)

