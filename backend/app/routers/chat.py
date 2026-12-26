import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.dependencies import get_current_user
from app.database import get_db
from app.models.user import User
from app.routers.ws import _open_db_session
from app.schemas.chat import (
    ChatHistoryResponse,
    ChatMessageCreateRequest,
    ChatMessageResponse,
    serialize_chat_message,
    serialize_ws_chat_event,
)
from app.services.chat_service import (
    DEFAULT_CHAT_HISTORY_LIMIT,
    MAX_CHAT_HISTORY_LIMIT,
    create_chat_message,
    ensure_match_exists,
    list_chat_messages,
)
from app.services.moderation_service import (
    ModerationProvider,
    ModerationUnavailableError,
    build_moderation_provider,
)
from app.services.prediction_service import MatchNotFoundError
from app.services.rate_limiter import (
    RateLimiter,
    RateLimiterUnavailableError,
    RollingWindowRateLimiter,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/matches",
    tags=["Fan Chat"],
)

_default_rate_limiter = RollingWindowRateLimiter(
    max_attempts=settings.CHAT_RATE_LIMIT_MAX_ATTEMPTS,
    window_seconds=settings.CHAT_RATE_LIMIT_WINDOW_SECONDS,
)


def get_chat_rate_limiter(request: Request) -> RateLimiter:
    return getattr(request.app.state, "chat_rate_limiter", _default_rate_limiter)


def get_moderation_provider() -> ModerationProvider:
    return build_moderation_provider(settings)


@router.get(
    "/{match_id}/chat",
    response_model=ChatHistoryResponse,
)
def read_chat_history(
    match_id: str,
    limit: int = Query(default=DEFAULT_CHAT_HISTORY_LIMIT, ge=1, le=MAX_CHAT_HISTORY_LIMIT),
    before_id: int | None = Query(default=None, ge=1),
    after_id: int | None = Query(default=None, ge=1),
    db: Session = Depends(get_db),
):
    """Retrieve cursor-paginated chat messages in chronological order."""
    if before_id is not None and after_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Cannot combine before_id and after_id parameters.",
        )

    try:
        return list_chat_messages(
            db,
            match_id=match_id,
            limit=limit,
            before_id=before_id,
            after_id=after_id,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )


def _verify_match_exists_sync(request: Request, match_id: str) -> None:
    with _open_db_session(request.app) as tx_db:
        ensure_match_exists(tx_db, match_id)


def _persist_chat_message_sync(
    request: Request,
    match_id: str,
    user_id: int,
    text: str,
):
    with _open_db_session(request.app) as tx_db:
        return create_chat_message(tx_db, match_id=match_id, user_id=user_id, text=text)


@router.post(
    "/{match_id}/chat",
    response_model=ChatMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_chat_message(
    match_id: str,
    data: ChatMessageCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    rate_limiter: RateLimiter = Depends(get_chat_rate_limiter),
    moderation_provider: ModerationProvider = Depends(get_moderation_provider),
):
    """Submit a fan chat message through rolling rate limit and AI moderation."""
    user_id = current_user.id
    display_name = current_user.name

    # Release the auth read transaction and pool connection before any external AI call.
    db.rollback()
    db.close()

    try:
        await asyncio.to_thread(_verify_match_exists_sync, request, match_id)
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )

    try:
        decision = rate_limiter.check_and_record(user_id)
    except RateLimiterUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Rate limit exceeded: max {decision.limit} messages per "
                f"{int(decision.window_seconds)} seconds. Please wait {decision.retry_after_seconds}s."
            ),
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )

    # Run external AI moderation outside any database transaction or row lock.
    try:
        mod_decision = await asyncio.to_thread(moderation_provider.evaluate, data.text)
    except ModerationUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )

    if not mod_decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Message rejected by moderation: {mod_decision.reason}",
        )

    try:
        saved = await asyncio.to_thread(
            _persist_chat_message_sync,
            request,
            match_id,
            user_id,
            data.text,
        )
    except SQLAlchemyError:
        logger.warning("Database error saving chat message for match_id=%s", match_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to save chat message right now. Please try again.",
        )

    publisher = getattr(request.app.state, "publisher", None)
    if publisher is not None:
        ws_event = serialize_ws_chat_event(saved, display_name)
        await publisher.publish_event(match_id, ws_event)

    return serialize_chat_message(saved, display_name)
