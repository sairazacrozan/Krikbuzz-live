import logging

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.dependencies import require_admin
from app.database import get_db
from app.models.ball import Ball
from app.models.match import Match
from app.models.user import User
from app.realtime.publisher import publish_delivery_result
from app.schemas.match import (
    BallReplayResponse,
    DeliveryEventPayload,
    MatchResponse,
    serialize_ball,
    serialize_delivery_event,
    serialize_match,
)
from app.simulation.service import generate_next_delivery

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/matches",
    tags=["Matches"],
)


@router.get(
    "",
    response_model=list[MatchResponse],
)
def list_matches(
    db: Session = Depends(get_db),
):
    """Return all matches with live scoreboard and run-rate metrics."""
    matches = db.scalars(
        select(Match).order_by(Match.created_at.asc(), Match.id.asc())
    ).all()
    return [serialize_match(match) for match in matches]


@router.get(
    "/{match_id}/balls",
    response_model=BallReplayResponse,
)
def replay_match_balls(
    match_id: str,
    since: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """Return every persisted delivery for a match with seq > since in ascending order."""
    match_exists = db.scalar(
        select(Match.id).where(Match.id == match_id)
    )
    if match_exists is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )

    balls = db.scalars(
        select(Ball)
        .where(Ball.match_id == match_id, Ball.seq > since)
        .order_by(Ball.seq.asc())
    ).all()

    return BallReplayResponse(
        balls=[serialize_ball(ball) for ball in balls]
    )


@router.post(
    "/{match_id}/simulate",
    response_model=DeliveryEventPayload,
)
def simulate_delivery(
    match_id: str,
    request: Request,
    _current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Administrator-only endpoint to atomically simulate and persist one delivery."""
    try:
        result = generate_next_delivery(
            db,
            match_id=match_id,
            lock_timeout_ms=settings.SIMULATOR_LOCK_TIMEOUT_MS,
            statement_timeout_ms=settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
        )
    except LookupError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )
    except SQLAlchemyError:
        logger.warning("Database error during manual simulation for match_id=%s", match_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to simulate delivery right now. Please try again.",
        )

    publisher = getattr(request.app.state, "publisher", None)
    if publisher is not None and result is not None:
        try:
            anyio.from_thread.run(publish_delivery_result, publisher, result)
        except RuntimeError:
            loop = getattr(request.app.state, "event_loop", None)
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(
                    loop.create_task,
                    publish_delivery_result(publisher, result),
                )

    coordinator = getattr(request.app.state, "commentary_coordinator", None)
    if coordinator is not None and result is not None:
        loop = getattr(request.app.state, "event_loop", None)
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(coordinator.enqueue_delivery, result)

    return serialize_delivery_event(result)
