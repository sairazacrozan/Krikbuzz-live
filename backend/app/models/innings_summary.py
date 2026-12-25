from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class InningsSummary(Base):
    __tablename__ = "innings_summaries"
    __mapper_args__ = {"eager_defaults": True}
    __table_args__ = (
        UniqueConstraint(
            "match_id",
            "match_cycle_id",
            "innings",
            name="uq_innings_summaries_scope",
        ),
        Index(
            "ix_innings_summaries_match_cycle",
            "match_id",
            "match_cycle_id",
        ),
        CheckConstraint("match_cycle_id >= 1", name="ck_innings_summaries_cycle_positive"),
        CheckConstraint("innings IN (1, 2)", name="ck_innings_summaries_innings"),
        CheckConstraint("source IN ('ai', 'fallback')", name="ck_innings_summaries_source"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    match_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("matches.id", ondelete="RESTRICT"),
        nullable=False,
    )

    match_cycle_id: Mapped[int] = mapped_column(Integer, nullable=False)
    innings: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    stats_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
