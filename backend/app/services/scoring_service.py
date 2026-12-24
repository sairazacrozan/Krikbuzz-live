from dataclasses import dataclass
from datetime import datetime, timezone
import logging

from sqlalchemy import case, func, select, text, update
from sqlalchemy.orm import Session

from app.models.ball import Ball
from app.models.match import Match, MatchStatus
from app.models.prediction import Prediction, PredictionBucket, PredictionStatus
from app.simulation.rules import BALLS_PER_OVER, MAX_LEGAL_BALLS, MAX_WICKETS

logger = logging.getLogger(__name__)

_BUCKET_ORDER: dict[PredictionBucket, int] = {
    PredictionBucket.LOW: 0,
    PredictionBucket.MEDIUM: 1,
    PredictionBucket.HIGH: 2,
}


@dataclass(frozen=True)
class OverScoringSummary:
    """Aggregate scoring outcome prepared for Phase 5.3 leaderboard updates."""

    match_id: str
    match_cycle_id: int
    innings: int
    completed_over: int | None
    actual_runs: int | None
    actual_bucket: PredictionBucket | None
    predictions_scored: int
    predictions_voided: int
    innings_completed: bool


def determine_actual_bucket(actual_runs: int) -> PredictionBucket:
    """Map total runs scored in an over to its prediction bucket."""
    if actual_runs < 0:
        raise ValueError("actual_runs cannot be negative")
    if actual_runs <= 5:
        return PredictionBucket.LOW
    if actual_runs <= 10:
        return PredictionBucket.MEDIUM
    return PredictionBucket.HIGH


def calculate_prediction_points(
    predicted_bucket: PredictionBucket,
    actual_bucket: PredictionBucket,
) -> int:
    """Award 10 points for exact bucket, 3 for adjacent, and 0 otherwise."""
    diff = abs(_BUCKET_ORDER[predicted_bucket] - _BUCKET_ORDER[actual_bucket])
    if diff == 0:
        return 10
    if diff == 1:
        return 3
    return 0


def is_over_completed(ball: Ball) -> bool:
    """Return True only when the delivery is the 6th legal ball of an over."""
    return (
        bool(ball.is_legal_delivery)
        and ball.score_legal_balls > 0
        and ball.score_legal_balls % BALLS_PER_OVER == 0
    )


def did_innings_end_on_ball(ball: Ball, match: Match) -> bool:
    """Return True if the delivery ended the innings (using ball's original innings)."""
    if ball.innings == 1:
        return (
            ball.score_legal_balls >= MAX_LEGAL_BALLS
            or ball.score_wickets >= MAX_WICKETS
            or (match.match_cycle_id == ball.match_cycle_id and match.current_innings > 1)
        )
    return (
        match.match_cycle_id == ball.match_cycle_id
        and match.status == MatchStatus.COMPLETED
    )


def _expire_loaded_predictions(db: Session) -> None:
    for obj in list(db.identity_map.values()):
        if isinstance(obj, Prediction):
            db.expire(obj)


def _sum_over_runs(
    db: Session,
    match_id: str,
    match_cycle_id: int,
    innings: int,
    over_number: int,
) -> int:
    total = db.scalar(
        select(func.coalesce(func.sum(Ball.total_runs), 0)).where(
            Ball.match_id == match_id,
            Ball.match_cycle_id == match_cycle_id,
            Ball.innings == innings,
            Ball.over_number == over_number,
        )
    )
    return int(total or 0)


def score_completed_over_predictions(
    db: Session,
    match_id: str,
    match_cycle_id: int,
    innings: int,
    over_number: int,
    scored_at: datetime | None = None,
) -> tuple[int, int, PredictionBucket]:
    """Score all pending predictions for one completed 6-ball over in a single UPDATE."""
    now = scored_at or datetime.now(timezone.utc)
    actual_runs = _sum_over_runs(db, match_id, match_cycle_id, innings, over_number)
    actual_bucket = determine_actual_bucket(actual_runs)

    points_expr = case(
        (
            Prediction.bucket == PredictionBucket.LOW,
            calculate_prediction_points(PredictionBucket.LOW, actual_bucket),
        ),
        (
            Prediction.bucket == PredictionBucket.MEDIUM,
            calculate_prediction_points(PredictionBucket.MEDIUM, actual_bucket),
        ),
        (
            Prediction.bucket == PredictionBucket.HIGH,
            calculate_prediction_points(PredictionBucket.HIGH, actual_bucket),
        ),
        else_=0,
    )

    stmt = (
        update(Prediction)
        .where(
            Prediction.match_id == match_id,
            Prediction.match_cycle_id == match_cycle_id,
            Prediction.innings == innings,
            Prediction.over_number == over_number,
            Prediction.status == PredictionStatus.PENDING,
        )
        .values(
            status=PredictionStatus.SCORED,
            actual_runs=actual_runs,
            points_awarded=points_expr,
            scored_at=now,
        )
    )
    result = db.execute(stmt, execution_options={"synchronize_session": False})
    _expire_loaded_predictions(db)
    return int(result.rowcount or 0), actual_runs, actual_bucket


def void_over_predictions(
    db: Session,
    match_id: str,
    match_cycle_id: int,
    innings: int,
    over_number: int,
    actual_runs: int | None,
    scored_at: datetime | None = None,
) -> int:
    """Void all pending predictions for a single partially completed over."""
    now = scored_at or datetime.now(timezone.utc)
    stmt = (
        update(Prediction)
        .where(
            Prediction.match_id == match_id,
            Prediction.match_cycle_id == match_cycle_id,
            Prediction.innings == innings,
            Prediction.over_number == over_number,
            Prediction.status == PredictionStatus.PENDING,
        )
        .values(
            status=PredictionStatus.VOID,
            actual_runs=actual_runs,
            points_awarded=0,
            scored_at=now,
        )
    )
    result = db.execute(stmt, execution_options={"synchronize_session": False})
    _expire_loaded_predictions(db)
    return int(result.rowcount or 0)


def void_unplayed_overs_predictions(
    db: Session,
    match_id: str,
    match_cycle_id: int,
    innings: int,
    after_over_number: int,
    scored_at: datetime | None = None,
) -> int:
    """Void all pending predictions for overs after after_over_number (actual_runs=None)."""
    now = scored_at or datetime.now(timezone.utc)
    stmt = (
        update(Prediction)
        .where(
            Prediction.match_id == match_id,
            Prediction.match_cycle_id == match_cycle_id,
            Prediction.innings == innings,
            Prediction.over_number > after_over_number,
            Prediction.status == PredictionStatus.PENDING,
        )
        .values(
            status=PredictionStatus.VOID,
            actual_runs=None,
            points_awarded=0,
            scored_at=now,
        )
    )
    result = db.execute(stmt, execution_options={"synchronize_session": False})
    _expire_loaded_predictions(db)
    return int(result.rowcount or 0)


def score_predictions_for_delivery(
    db: Session,
    ball: Ball,
    match: Match,
    scored_at: datetime | None = None,
) -> OverScoringSummary | None:
    """Score completed overs and finalize predictions if the innings ended on this ball.

    Must be called inside the same locked transaction after flushing `ball`.
    Returns None immediately without extra DB queries on mid-over deliveries.
    """
    over_done = is_over_completed(ball)
    innings_done = did_innings_end_on_ball(ball, match)

    if not over_done and not innings_done:
        return None

    now = scored_at or datetime.now(timezone.utc)
    scored_count = 0
    voided_count = 0
    completed_over: int | None = None
    actual_runs: int | None = None
    actual_bucket: PredictionBucket | None = None

    if over_done:
        completed_over = ball.over_number
        scored_count, actual_runs, actual_bucket = score_completed_over_predictions(
            db,
            match_id=ball.match_id,
            match_cycle_id=ball.match_cycle_id,
            innings=ball.innings,
            over_number=ball.over_number,
            scored_at=now,
        )

    if innings_done:
        if not over_done:
            # Partially played final over: retain partial actual_runs and void with 0 pts.
            partial_runs = _sum_over_runs(
                db,
                ball.match_id,
                ball.match_cycle_id,
                ball.innings,
                ball.over_number,
            )
            voided_count += void_over_predictions(
                db,
                match_id=ball.match_id,
                match_cycle_id=ball.match_cycle_id,
                innings=ball.innings,
                over_number=ball.over_number,
                actual_runs=partial_runs,
                scored_at=now,
            )

        voided_count += void_unplayed_overs_predictions(
            db,
            match_id=ball.match_id,
            match_cycle_id=ball.match_cycle_id,
            innings=ball.innings,
            after_over_number=ball.over_number,
            scored_at=now,
        )

    return OverScoringSummary(
        match_id=ball.match_id,
        match_cycle_id=ball.match_cycle_id,
        innings=ball.innings,
        completed_over=completed_over,
        actual_runs=actual_runs,
        actual_bucket=actual_bucket,
        predictions_scored=scored_count,
        predictions_voided=voided_count,
        innings_completed=innings_done,
    )


def _is_innings_finished(match: Match, target_cycle_id: int, target_innings: int) -> bool:
    if match.match_cycle_id > target_cycle_id:
        return True
    if match.match_cycle_id < target_cycle_id:
        return False
    if match.current_innings > target_innings:
        return True
    return match.current_innings == target_innings and match.status == MatchStatus.COMPLETED


def reconcile_pending_predictions(
    db: Session,
    match_id: str | None = None,
    batch_size: int = 200,
    lock_timeout_ms: int = 3000,
    statement_timeout_ms: int = 5000,
) -> dict[str, int]:
    """Idempotently reconcile pending predictions for already-finished overs/innings."""
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
    safe_batch = max(1, int(batch_size))
    scored_total = 0
    voided_total = 0
    groups_checked = 0

    try:
        if dialect_name == "postgresql":
            db.execute(
                text(
                    "SELECT set_config('lock_timeout', :lock_ms, true), "
                    "set_config('statement_timeout', :stmt_ms, true)"
                ),
                {
                    "lock_ms": f"{max(100, int(lock_timeout_ms))}ms",
                    "stmt_ms": f"{max(100, int(statement_timeout_ms))}ms",
                },
            )

        match_stmt = select(Match)
        if match_id is not None:
            match_stmt = match_stmt.where(Match.id == match_id)
        if dialect_name == "postgresql":
            match_stmt = match_stmt.with_for_update()

        matches = list(db.scalars(match_stmt).all())
        now = datetime.now(timezone.utc)

        for match in matches:
            group_stmt = (
                select(
                    Prediction.match_cycle_id,
                    Prediction.innings,
                    Prediction.over_number,
                )
                .distinct()
                .where(
                    Prediction.match_id == match.id,
                    Prediction.status == PredictionStatus.PENDING,
                )
                .order_by(
                    Prediction.match_cycle_id.asc(),
                    Prediction.innings.asc(),
                    Prediction.over_number.asc(),
                )
                .limit(safe_batch)
            )
            groups = list(db.execute(group_stmt).all())

            for cycle_id, innings, over_number in groups:
                groups_checked += 1
                legal_count = int(
                    db.scalar(
                        select(func.count(Ball.id)).where(
                            Ball.match_id == match.id,
                            Ball.match_cycle_id == cycle_id,
                            Ball.innings == innings,
                            Ball.over_number == over_number,
                            Ball.is_legal_delivery.is_(True),
                        )
                    )
                    or 0
                )

                if legal_count >= BALLS_PER_OVER:
                    scored, _, _ = score_completed_over_predictions(
                        db,
                        match_id=match.id,
                        match_cycle_id=cycle_id,
                        innings=innings,
                        over_number=over_number,
                        scored_at=now,
                    )
                    scored_total += scored
                elif _is_innings_finished(match, cycle_id, innings):
                    ball_count = int(
                        db.scalar(
                            select(func.count(Ball.id)).where(
                                Ball.match_id == match.id,
                                Ball.match_cycle_id == cycle_id,
                                Ball.innings == innings,
                                Ball.over_number == over_number,
                            )
                        )
                        or 0
                    )
                    partial_runs = (
                        _sum_over_runs(db, match.id, cycle_id, innings, over_number)
                        if ball_count > 0
                        else None
                    )
                    voided_total += void_over_predictions(
                        db,
                        match_id=match.id,
                        match_cycle_id=cycle_id,
                        innings=innings,
                        over_number=over_number,
                        actual_runs=partial_runs,
                        scored_at=now,
                    )

        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "groups_checked": groups_checked,
        "predictions_scored": scored_total,
        "predictions_voided": voided_total,
    }


def main() -> None:
    """CLI entrypoint for idempotent historical prediction reconciliation."""
    from app.database import SessionLocal

    with SessionLocal() as db:
        summary = reconcile_pending_predictions(db)
        print("Reconciliation summary:", summary)


if __name__ == "__main__":
    main()
