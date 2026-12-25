from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    true,
)
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.match import Match


class ExtraType(str, Enum):
    WIDE = "wide"
    NO_BALL = "no_ball"
    BYE = "bye"
    LEG_BYE = "leg_bye"


class Ball(Base):
    __tablename__ = "balls"
    __mapper_args__ = {"eager_defaults": True}
    __table_args__ = (
        UniqueConstraint("match_id", "seq", name="uq_balls_match_seq"),
        Index("ix_balls_match_cycle_seq", "match_id", "match_cycle_id", "seq"),
        Index("ix_balls_match_innings_seq", "match_id", "innings", "seq"),
        CheckConstraint("seq >= 1", name="ck_balls_seq_positive"),
        CheckConstraint("match_cycle_id >= 1", name="ck_balls_cycle_id_positive"),
        CheckConstraint("innings IN (1, 2)", name="ck_balls_innings"),
        CheckConstraint("over_number >= 0", name="ck_balls_over_non_negative"),
        CheckConstraint("ball_in_over >= 1 AND ball_in_over <= 6", name="ck_balls_ball_in_over_range"),
        CheckConstraint("runs_off_bat >= 0", name="ck_balls_runs_off_bat_non_negative"),
        CheckConstraint("extra_runs >= 0", name="ck_balls_extra_runs_non_negative"),
        CheckConstraint("total_runs = runs_off_bat + extra_runs", name="ck_balls_total_runs_sum"),
        CheckConstraint(
            "(extra_type IS NULL AND extra_runs = 0) OR (extra_type IS NOT NULL AND extra_runs >= 1)",
            name="ck_balls_extra_consistency",
        ),
        CheckConstraint("score_runs >= 0", name="ck_balls_score_runs_non_negative"),
        CheckConstraint("score_wickets >= 0 AND score_wickets <= 10", name="ck_balls_score_wickets_range"),
        CheckConstraint("score_legal_balls >= 0", name="ck_balls_score_legal_balls_non_negative"),
    )

    id: Mapped[int] = mapped_column(
        primary_key=True,
    )

    match_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("matches.id", ondelete="RESTRICT"),
        nullable=False,
    )

    seq: Mapped[int] = mapped_column(
        Integer,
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

    ball_in_over: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    batter: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    bowler: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    runs_off_bat: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    extra_runs: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    extra_type: Mapped[ExtraType | None] = mapped_column(
        SQLEnum(
            ExtraType,
            name="extra_type",
            values_callable=lambda items: [i.value for i in items],
        ),
        nullable=True,
    )

    total_runs: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    is_wicket: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )

    wicket_type: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    dismissed_player: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
    )

    is_legal_delivery: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=true(),
        nullable=False,
    )

    score_runs: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    score_wickets: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    score_legal_balls: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    commentary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    commentary_source: Mapped[str] = mapped_column(
        String(16),
        default="fallback",
        server_default="fallback",
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    match: Mapped["Match"] = relationship(
        back_populates="balls",
    )
