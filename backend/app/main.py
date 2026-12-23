
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import SessionLocal, engine
from app.routers.auth import router as auth_router
from app.routers.matches import router as matches_router
from app.seed import seed_demo_match
from app.simulation.worker import DemoMatchSimulator


def _seed_demo_sync() -> None:
    with SessionLocal() as db:
        seed_demo_match(db)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Manage background demo match seeding and simulator lifecycle."""
    simulator = DemoMatchSimulator(
        session_factory=SessionLocal,
        engine=engine,
        interval_seconds=settings.SIMULATOR_INTERVAL_SECONDS,
        lock_timeout_ms=settings.SIMULATOR_LOCK_TIMEOUT_MS,
        statement_timeout_ms=settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
    )
    application.state.simulator = simulator

    if settings.SIMULATOR_ENABLED:
        await asyncio.to_thread(_seed_demo_sync)
        await simulator.start()

    try:
        yield
    finally:
        await simulator.stop()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    debug=settings.DEBUG,
    lifespan=lifespan,
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)


app.include_router(auth_router)
app.include_router(matches_router)


@app.get("/api/health")
def health():
    return {"status": "ok"}

