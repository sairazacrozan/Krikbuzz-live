from datetime import datetime, timezone
import math

from sqlalchemy import case, func, literal_column, select
from sqlalchemy.orm import Session

from app.models.match import Match
from app.models.prediction import Prediction, PredictionStatus
from app.models.user import User
from app.schemas.leaderboard import (
    LeaderboardEntryResponse,
    LeaderboardPaginationResponse,
    LeaderboardResponse,
    PersonalLeaderboardResponse,
)
from app.services.prediction_service import MatchNotFoundError

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


def calculate_accuracy(correct_predictions: int, total_scored: int) -> float:
    """Compute prediction accuracy percentage excluding pending and void rows."""
    if total_scored <= 0:
        return 0.0
    return round((correct_predictions / total_scored) * 100.0, 2)


def _coerce_utc_datetime(value: datetime | str | None, fallback: datetime) -> datetime:
    if value is None:
        return fallback
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def get_match_leaderboard(
    db: Session,
    match_id: str,
    match_cycle_id: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> LeaderboardResponse:
    """Aggregate scored predictions per user using SQL window ranking and pagination."""
    match = db.get(Match, match_id)
    if match is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")

    target_cycle_id = match_cycle_id if match_cycle_id is not None else match.match_cycle_id
    safe_page = max(1, int(page))
    safe_page_size = min(MAX_PAGE_SIZE, max(1, int(page_size)))
    offset = (safe_page - 1) * safe_page_size

    correct_expr = func.coalesce(
        func.sum(case((Prediction.points_awarded == 10, 1), else_=0)),
        0,
    )
    adjacent_expr = func.coalesce(
        func.sum(case((Prediction.points_awarded == 3, 1), else_=0)),
        0,
    )
    incorrect_expr = func.coalesce(
        func.sum(case((Prediction.points_awarded == 0, 1), else_=0)),
        0,
    )
    total_points_expr = func.coalesce(func.sum(Prediction.points_awarded), 0)
    total_scored_expr = func.count(Prediction.id)

    agg_cte = (
        select(
            Prediction.user_id.label("user_id"),
            User.name.label("display_name"),
            total_points_expr.label("total_points"),
            total_scored_expr.label("total_scored"),
            correct_expr.label("correct_predictions"),
            adjacent_expr.label("adjacent_predictions"),
            incorrect_expr.label("incorrect_predictions"),
            func.max(Prediction.scored_at).label("last_scored_at"),
        )
        .join(User, User.id == Prediction.user_id)
        .where(
            Prediction.match_id == match_id,
            Prediction.match_cycle_id == target_cycle_id,
            Prediction.status == PredictionStatus.SCORED,
        )
        .group_by(Prediction.user_id, User.name)
        .cte("scored_leaderboard_agg")
    )

    ranked_stmt = (
        select(
            agg_cte.c.user_id,
            agg_cte.c.display_name,
            agg_cte.c.total_points,
            agg_cte.c.total_scored,
            agg_cte.c.correct_predictions,
            agg_cte.c.adjacent_predictions,
            agg_cte.c.incorrect_predictions,
            func.rank()
            .over(
                order_by=(
                    agg_cte.c.total_points.desc(),
                    agg_cte.c.correct_predictions.desc(),
                )
            )
            .label("rank"),
            func.count().over().label("total_participants"),
            func.max(agg_cte.c.last_scored_at).over().label("latest_scored_at"),
        )
        .order_by(
            agg_cte.c.total_points.desc(),
            agg_cte.c.correct_predictions.desc(),
            agg_cte.c.user_id.asc(),
        )
        .offset(offset)
        .limit(safe_page_size)
    )

    rows = db.execute(ranked_stmt).all()

    if rows:
        total_participants = int(rows[0].total_participants)
        updated_at = _coerce_utc_datetime(rows[0].latest_scored_at, match.updated_at)
    elif safe_page > 1:
        # Past-the-end pages still report accurate total_participants without an extra query on page 1.
        total_participants = int(
            db.scalar(
                select(func.count(func.distinct(Prediction.user_id))).where(
                    Prediction.match_id == match_id,
                    Prediction.match_cycle_id == target_cycle_id,
                    Prediction.status == PredictionStatus.SCORED,
                )
            )
            or 0
        )
        updated_at = _coerce_utc_datetime(match.updated_at, datetime.now(timezone.utc))
    else:
        total_participants = 0
        updated_at = _coerce_utc_datetime(match.updated_at, datetime.now(timezone.utc))

    entries = [
        LeaderboardEntryResponse(
            user_id=int(row.user_id),
            display_name=row.display_name,
            total_points=int(row.total_points),
            total_scored=int(row.total_scored),
            correct_predictions=int(row.correct_predictions),
            adjacent_predictions=int(row.adjacent_predictions),
            incorrect_predictions=int(row.incorrect_predictions),
            accuracy=calculate_accuracy(
                int(row.correct_predictions),
                int(row.total_scored),
            ),
            rank=int(row.rank),
        )
        for row in rows
    ]

    total_pages = math.ceil(total_participants / safe_page_size) if total_participants > 0 else 0
    pagination = LeaderboardPaginationResponse(
        page=safe_page,
        page_size=safe_page_size,
        total_pages=total_pages,
        has_next=safe_page < total_pages,
        has_prev=safe_page > 1 and total_participants > 0,
    )

    return LeaderboardResponse(
        match_id=match.id,
        match_cycle_id=target_cycle_id,
        entries=entries,
        total_participants=total_participants,
        pagination=pagination,
        updated_at=updated_at,
    )


def get_personal_leaderboard_stats(
    db: Session,
    match_id: str,
    user: User,
    match_cycle_id: int | None = None,
) -> PersonalLeaderboardResponse:
    """Return the authenticated user's competitive rank and full prediction counts."""
    match = db.get(Match, match_id)
    if match is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")

    target_cycle_id = match_cycle_id if match_cycle_id is not None else match.match_cycle_id

    stats_row = db.execute(
        select(
            func.coalesce(
                func.sum(
                    case(
                        (Prediction.status == PredictionStatus.SCORED, Prediction.points_awarded),
                        else_=0,
                    )
                ),
                0,
            ).label("total_points"),
            func.coalesce(
                func.sum(case((Prediction.status == PredictionStatus.SCORED, 1), else_=0)),
                0,
            ).label("total_scored"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (Prediction.status == PredictionStatus.SCORED)
                            & (Prediction.points_awarded == 10),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("correct_predictions"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (Prediction.status == PredictionStatus.SCORED)
                            & (Prediction.points_awarded == 3),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("adjacent_predictions"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (Prediction.status == PredictionStatus.SCORED)
                            & (Prediction.points_awarded == 0),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("incorrect_predictions"),
            func.coalesce(
                func.sum(case((Prediction.status == PredictionStatus.PENDING, 1), else_=0)),
                0,
            ).label("pending_predictions"),
            func.coalesce(
                func.sum(case((Prediction.status == PredictionStatus.VOID, 1), else_=0)),
                0,
            ).label("void_predictions"),
        ).where(
            Prediction.user_id == user.id,
            Prediction.match_id == match_id,
            Prediction.match_cycle_id == target_cycle_id,
        )
    ).one()

    total_points = int(stats_row.total_points or 0)
    total_scored = int(stats_row.total_scored or 0)
    correct_predictions = int(stats_row.correct_predictions or 0)
    adjacent_predictions = int(stats_row.adjacent_predictions or 0)
    incorrect_predictions = int(stats_row.incorrect_predictions or 0)
    pending_predictions = int(stats_row.pending_predictions or 0)
    void_predictions = int(stats_row.void_predictions or 0)

    rank: int | None = None
    if total_scored > 0:
        user_totals_cte = (
            select(
                Prediction.user_id.label("user_id"),
                func.coalesce(func.sum(Prediction.points_awarded), 0).label("pts"),
                func.coalesce(
                    func.sum(case((Prediction.points_awarded == 10, 1), else_=0)),
                    0,
                ).label("correct_cnt"),
            )
            .where(
                Prediction.match_id == match_id,
                Prediction.match_cycle_id == target_cycle_id,
                Prediction.status == PredictionStatus.SCORED,
            )
            .group_by(Prediction.user_id)
            .cte("user_scored_totals")
        )
        ahead_count = int(
            db.scalar(
                select(func.count(literal_column("1")))
                .select_from(user_totals_cte)
                .where(
                    (user_totals_cte.c.pts > total_points)
                    | (
                        (user_totals_cte.c.pts == total_points)
                        & (user_totals_cte.c.correct_cnt > correct_predictions)
                    )
                )
            )
            or 0
        )
        rank = ahead_count + 1

    return PersonalLeaderboardResponse(
        match_id=match.id,
        match_cycle_id=target_cycle_id,
        user_id=user.id,
        display_name=user.name,
        rank=rank,
        total_points=total_points,
        total_scored=total_scored,
        correct_predictions=correct_predictions,
        adjacent_predictions=adjacent_predictions,
        incorrect_predictions=incorrect_predictions,
        pending_predictions=pending_predictions,
        void_predictions=void_predictions,
        accuracy=calculate_accuracy(correct_predictions, total_scored),
    )
