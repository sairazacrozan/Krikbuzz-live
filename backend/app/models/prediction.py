from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.match import Match
    from app.models.user import User


class PredictionBucket(str, Enum):
    LOW = "0-5"
    MEDIUM = "6-10"
    HIGH = "11+"


class PredictionStatus(str, Enum):
    PENDING = "pending"
    SCORED = "scored"
    VOID = "void"


class Prediction(Base):
    __tablename__ = "predictions"
    __mapper_args__ = {"eager_defaults": True}
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "match_id",
            "match_cycle_id",
            "innings",
            "over_number",
            name="uq_predictions_user_match_cycle_innings_over",
        ),
        Index(
            "ix_predictions_match_cycle_innings_over_status",
            "match_id",
            "match_cycle_id",
            "innings",
            "over_number",
            "status",
        ),
        Index(
            "ix_predictions_user_match_created",
            "user_id",
            "match_id",
            "created_at",
        ),
        CheckConstraint("match_cycle_id >= 1", name="ck_predictions_cycle_id_positive"),
        CheckConstraint("innings IN (1, 2)", name="ck_predictions_innings"),
        CheckConstraint("over_number >= 0 AND over_number < 20", name="ck_predictions_over_range"),
        CheckConstraint(
            "points_awarded IS NULL OR points_awarded IN (0, 3, 10)",
            name="ck_predictions_points_valid",
        ),
        CheckConstraint(
            "actual_runs IS NULL OR actual_runs >= 0",
            name="ck_predictions_actual_runs_non_negative",
        ),
        CheckConstraint(
            "(status = 'pending' AND points_awarded IS NULL AND actual_runs IS NULL AND scored_at IS NULL) "
            "OR (status = 'scored' AND points_awarded IS NOT NULL AND actual_runs IS NOT NULL AND scored_at IS NOT NULL) "
            "OR (status = 'void' AND (points_awarded IS NULL OR points_awarded = 0) AND scored_at IS NOT NULL)",
            name="ck_predictions_status_consistency",
        ),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
    )

    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    match_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("matches.id", ondelete="RESTRICT"),
        nullable=False,
    )

    match_cycle_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    innings: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    over_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    bucket: Mapped[PredictionBucket] = mapped_column(
        SQLEnum(
            PredictionBucket,
            name="prediction_bucket",
            values_callable=lambda buckets: [b.value for b in buckets],
        ),
        nullable=False,
    )

    status: Mapped[PredictionStatus] = mapped_column(
        SQLEnum(
            PredictionStatus,
            name="prediction_status",
            values_callable=lambda statuses: [s.value for s in statuses],
        ),
        default=PredictionStatus.PENDING,
        server_default=PredictionStatus.PENDING.value,
        nullable=False,
    )

    points_awarded: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    actual_runs: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    scored_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    user: Mapped["User"] = relationship()
    match: Mapped["Match"] = relationship()
