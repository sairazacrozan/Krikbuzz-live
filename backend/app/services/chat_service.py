from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.chat_message import ChatMessage
from app.models.match import Match
from app.models.user import User
from app.schemas.chat import ChatHistoryResponse, ChatMessageResponse, serialize_chat_message
from app.services.prediction_service import MatchNotFoundError

DEFAULT_CHAT_HISTORY_LIMIT = 50
MAX_CHAT_HISTORY_LIMIT = 100


def ensure_match_exists(db: Session, match_id: str) -> None:
    """Verify match exists and end implicit read transaction before external calls."""
    exists = db.scalar(select(Match.id).where(Match.id == match_id))
    db.rollback()
    if exists is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")


def create_chat_message(
    db: Session,
    match_id: str,
    user_id: int,
    text: str,
) -> ChatMessage:
    """Persist a pre-moderated chat message in a short write transaction."""
    msg = ChatMessage(
        match_id=match_id,
        user_id=user_id,
        text=text,
    )
    try:
        db.add(msg)
        db.commit()
        db.refresh(msg)
    except Exception:
        db.rollback()
        raise
    return msg


def list_chat_messages(
    db: Session,
    match_id: str,
    limit: int = DEFAULT_CHAT_HISTORY_LIMIT,
    before_id: int | None = None,
    after_id: int | None = None,
) -> ChatHistoryResponse:
    """Fetch cursor-paginated chat history ordered chronologically (oldest -> newest)."""
    if before_id is not None and after_id is not None:
        raise ValueError("Cannot specify both before_id and after_id")

    exists = db.scalar(select(Match.id).where(Match.id == match_id))
    if exists is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")

    safe_limit = min(MAX_CHAT_HISTORY_LIMIT, max(1, int(limit)))
    base_stmt = (
        select(ChatMessage, User.name)
        .join(User, User.id == ChatMessage.user_id)
        .where(ChatMessage.match_id == match_id)
    )

    if after_id is not None:
        rows = db.execute(
            base_stmt.where(ChatMessage.id > after_id)
            .order_by(ChatMessage.id.asc())
            .limit(safe_limit)
        ).all()
        has_more_older = False
    else:
        stmt = base_stmt
        if before_id is not None:
            stmt = stmt.where(ChatMessage.id < before_id)
        raw_desc = db.execute(
            stmt.order_by(ChatMessage.id.desc()).limit(safe_limit + 1)
        ).all()
        has_more_older = len(raw_desc) > safe_limit
        rows = list(reversed(raw_desc[:safe_limit]))

    messages: list[ChatMessageResponse] = [
        serialize_chat_message(msg, display_name)
        for msg, display_name in rows
    ]

    return ChatHistoryResponse(
        match_id=match_id,
        messages=messages,
        limit=safe_limit,
        has_more_older=has_more_older,
        oldest_id=messages[0].id if messages else None,
        newest_id=messages[-1].id if messages else None,
    )
