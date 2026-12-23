from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, Integer, String, func
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.ball import Ball


class MatchStatus(str, Enum):
    UPCOMING = "upcoming"
    LIVE = "live"
    INNINGS_BREAK = "innings_break"
    COMPLETED = "completed"


class Match(Base):
    __tablename__ = "matches"
    __table_args__ = (
        CheckConstraint("current_innings IN (1, 2)", name="ck_matches_current_innings"),
        CheckConstraint("batting_team <> bowling_team", name="ck_matches_distinct_active_teams"),
        CheckConstraint("runs >= 0", name="ck_matches_runs_non_negative"),
        CheckConstraint("wickets >= 0 AND wickets <= 10", name="ck_matches_wickets_range"),
        CheckConstraint("legal_balls >= 0", name="ck_matches_legal_balls_non_negative"),
        CheckConstraint(
            "first_innings_total IS NULL OR first_innings_total >= 0",
            name="ck_matches_first_innings_total_non_negative",
        ),
        CheckConstraint(
            "target_score IS NULL OR target_score >= 1",
            name="ck_matches_target_score_positive",
        ),
        CheckConstraint("latest_seq >= 0", name="ck_matches_latest_seq_non_negative"),
        CheckConstraint("match_cycle_id >= 1", name="ck_matches_cycle_id_positive"),
    )

    id: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
    )

    team_a_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    team_a_short: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )

    team_b_name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    team_b_short: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )

    status: Mapped[MatchStatus] = mapped_column(
        SQLEnum(
            MatchStatus,
            name="match_status",
            values_callable=lambda statuses: [s.value for s in statuses],
        ),
        default=MatchStatus.UPCOMING,
        server_default=MatchStatus.UPCOMING.value,
        index=True,
        nullable=False,
    )

    current_innings: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default="1",
        nullable=False,
    )

    batting_team: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    bowling_team: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    runs: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    wickets: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    legal_balls: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    first_innings_total: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    target_score: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    latest_seq: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )

    match_cycle_id: Mapped[int] = mapped_column(
        Integer,
        default=1,
        server_default="1",
        nullable=False,
    )

    result: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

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

    balls: Mapped[list["Ball"]] = relationship(
        back_populates="match",
        order_by="Ball.seq",
    )
