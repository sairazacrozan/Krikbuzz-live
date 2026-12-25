
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, text

from app.config import settings
from app.database import SessionLocal, engine
from app.models.ball import Ball
from app.models.match import Match
from app.realtime import ConnectionManager, InMemoryEventPublisher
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
from app.simulation.worker import DemoMatchSimulator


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
    """Manage background demo match seeding, simulator, AI commentary, and WebSocket hub."""
    application.state.connection_manager = connection_manager
    application.state.publisher = event_publisher
    application.state.commentary_coordinator = commentary_coordinator
    application.state.event_loop = asyncio.get_running_loop()

    simulator = DemoMatchSimulator(
        session_factory=SessionLocal,
        engine=engine,
        match_id=settings.SIMULATOR_MATCH_ID,
        interval_seconds=settings.SIMULATOR_INTERVAL_SECONDS,
        lock_timeout_ms=settings.SIMULATOR_LOCK_TIMEOUT_MS,
        statement_timeout_ms=settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
        publisher=event_publisher,
        commentary_coordinator=commentary_coordinator,
    )
    application.state.simulator = simulator

    await commentary_coordinator.start()

    if settings.SIMULATOR_ENABLED:
        if settings.SIMULATOR_MATCH_ID == "demo":
            await asyncio.to_thread(_seed_demo_sync)
        await simulator.start()

    try:
        yield
    finally:
        await simulator.stop()
        await commentary_coordinator.stop()
        await event_publisher.close()
        await connection_manager.shutdown()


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

