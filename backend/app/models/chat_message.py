from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.match import Match
    from app.models.user import User


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __mapper_args__ = {"eager_defaults": True}
    __table_args__ = (
        Index(
            "ix_chat_messages_match_id_id",
            "match_id",
            "id",
        ),
        CheckConstraint(
            "length(trim(text)) > 0 AND length(text) <= 500",
            name="ck_chat_messages_text_non_empty",
        ),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
    )

    match_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("matches.id", ondelete="RESTRICT"),
        nullable=False,
    )

    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    text: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    user: Mapped["User"] = relationship()
    match: Mapped["Match"] = relationship()
