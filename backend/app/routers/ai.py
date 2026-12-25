import asyncio
from datetime import datetime, timezone
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.config import settings
from app.core.dependencies import get_current_user
from app.database import get_db
from app.models.user import User
from app.routers.ws import _open_db_session
from app.schemas.ai import AskMatchRequest, AskMatchResponse, InningsSummaryResponse
from app.services.ai_cricket_service import (
    answer_match_question,
    build_grounded_match_context,
    generate_innings_summary_text,
)
from app.services.gemini_client import (
    GeminiClient,
    GeminiSafetyBlockedError,
    GeminiUnavailableError,
    build_gemini_client,
)
from app.services.prediction_service import MatchNotFoundError
from app.services.rate_limiter import RateLimiter, RollingWindowRateLimiter

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/matches",
    tags=["Match AI"],
)

_ask_rate_limiter = RollingWindowRateLimiter(
    max_attempts=10,
    window_seconds=30.0,
)


def get_ask_rate_limiter() -> RateLimiter:
    return _ask_rate_limiter


def get_ai_gemini_client() -> GeminiClient | None:
    return build_gemini_client(settings)


def _load_match_context_sync(
    request: Request,
    match_id: str,
    match_cycle_id: int | None = None,
    innings_filter: int | None = None,
) -> dict:
    with _open_db_session(request.app) as tx_db:
        return build_grounded_match_context(
            tx_db,
            match_id=match_id,
            match_cycle_id=match_cycle_id,
            innings_filter=innings_filter,
        )


@router.post(
    "/{match_id}/ask",
    response_model=AskMatchResponse,
)
async def ask_the_match(
    match_id: str,
    data: AskMatchRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    rate_limiter: RateLimiter = Depends(get_ask_rate_limiter),
    gemini_client: GeminiClient | None = Depends(get_ai_gemini_client),
):
    """Answer a fan question strictly grounded in persisted PostgreSQL match facts."""
    user_id = current_user.id
    db.rollback()
    db.close()

    decision = rate_limiter.check_and_record(user_id)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Too many Ask the Match questions. Please wait {decision.retry_after_seconds}s."
            ),
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )

    try:
        context = await asyncio.to_thread(_load_match_context_sync, request, match_id)
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )

    try:
        answer, grounded_facts, model_name = await asyncio.to_thread(
            answer_match_question,
            data.question,
            context,
            gemini_client,
        )
    except GeminiSafetyBlockedError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Question was blocked by AI safety guidelines. Ask a cricket match question.",
        )
    except GeminiUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )

    return AskMatchResponse(
        match_id=match_id,
        match_cycle_id=int(context["match_cycle_id"]),
        question=data.question,
        answer=answer,
        grounded_facts=grounded_facts,
        model=model_name,
        answered_at=datetime.now(timezone.utc),
    )


@router.get(
    "/{match_id}/summary",
    response_model=InningsSummaryResponse,
)
async def get_match_summary(
    match_id: str,
    request: Request,
    match_cycle_id: int | None = Query(default=None, ge=1),
    innings: int | None = Query(default=None, ge=1, le=2),
    gemini_client: GeminiClient | None = Depends(get_ai_gemini_client),
):
    """Return a grounded innings or match summary (cached when available, fallback on quota limit)."""
    try:
        context = await asyncio.to_thread(
            _load_match_context_sync,
            request,
            match_id,
            match_cycle_id,
            innings,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )

    resolved_cycle = int(context["match_cycle_id"])
    resolved_innings = int(innings if innings is not None else context["current_innings"])

    coordinator = getattr(request.app.state, "commentary_coordinator", None)
    if coordinator is not None:
        cached = coordinator.get_cached_summary(match_id, resolved_cycle, resolved_innings)
        if cached is not None:
            return InningsSummaryResponse(
                match_id=match_id,
                match_cycle_id=resolved_cycle,
                innings=resolved_innings,
                summary=cached["summary"],
                source=cached["source"],
                stats_snapshot=cached["stats_snapshot"],
                generated_at=datetime.now(timezone.utc),
            )

    summary_text, source = await asyncio.to_thread(
        generate_innings_summary_text,
        context,
        resolved_innings,
        gemini_client,
    )

    return InningsSummaryResponse(
        match_id=match_id,
        match_cycle_id=resolved_cycle,
        innings=resolved_innings,
        summary=summary_text,
        source=source,
        stats_snapshot=context,
        generated_at=datetime.now(timezone.utc),
    )
