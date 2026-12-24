from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ball import Ball
from app.models.match import Match, MatchStatus
from app.models.prediction import Prediction, PredictionStatus
from app.schemas.prediction import (
    PredictionCreateRequest,
    PredictionEligibilityResponse,
)
from app.simulation.rules import BALLS_PER_OVER, MAX_OVERS


class MatchNotFoundError(LookupError):
    """Raised when the target match does not exist."""


class PredictionClosedError(ValueError):
    """Raised when predictions are closed for the target match, innings, or over."""


class DuplicatePredictionError(ValueError):
    """Raised when the user already predicted this over in the current cycle."""


def _apply_pg_timeouts(db: Session, lock_timeout_ms: int, statement_timeout_ms: int) -> None:
    dialect_name = db.bind.dialect.name if db.bind is not None else ""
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


def create_prediction(
    db: Session,
    user_id: int,
    match_id: str,
    data: PredictionCreateRequest,
    lock_timeout_ms: int = 3000,
    statement_timeout_ms: int = 5000,
) -> Prediction:
    """Validate and insert a prediction atomically under a Match row lock."""
    dialect_name = db.bind.dialect.name if db.bind is not None else ""

    try:
        _apply_pg_timeouts(db, lock_timeout_ms, statement_timeout_ms)

        stmt = select(Match).where(Match.id == match_id)
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update()

        match = db.scalar(stmt)
        if match is None:
            raise MatchNotFoundError(f"Match '{match_id}' not found")

        if match.status == MatchStatus.COMPLETED:
            raise PredictionClosedError(
                "Current match cycle is completed; wait for the next cycle to start"
            )

        if data.innings < match.current_innings:
            raise PredictionClosedError(
                f"Innings {data.innings} has already completed"
            )

        if data.innings > match.current_innings:
            raise PredictionClosedError(
                f"Innings {data.innings} has not started yet; predict overs in the active innings"
            )

        completed_overs = match.legal_balls // BALLS_PER_OVER
        if data.over < completed_overs:
            raise PredictionClosedError(
                f"Over {data.over} has already completed"
            )

        # Check balls table so an over whose first ball was a wide/no-ball is treated as started.
        over_started = (
            db.scalar(
                select(Ball.id)
                .where(
                    Ball.match_id == match.id,
                    Ball.match_cycle_id == match.match_cycle_id,
                    Ball.innings == data.innings,
                    Ball.over_number == data.over,
                )
                .limit(1)
            )
            is not None
        )
        if over_started:
            raise PredictionClosedError(
                f"Over {data.over} has already started"
            )

        duplicate = db.scalar(
            select(Prediction.id)
            .where(
                Prediction.user_id == user_id,
                Prediction.match_id == match.id,
                Prediction.match_cycle_id == match.match_cycle_id,
                Prediction.innings == data.innings,
                Prediction.over_number == data.over,
            )
            .limit(1)
        )
        if duplicate is not None:
            raise DuplicatePredictionError(
                "You have already submitted a prediction for this over"
            )

        prediction = Prediction(
            user_id=user_id,
            match_id=match.id,
            match_cycle_id=match.match_cycle_id,
            innings=data.innings,
            over_number=data.over,
            bucket=data.bucket,
            status=PredictionStatus.PENDING,
        )
        db.add(prediction)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise DuplicatePredictionError(
            "You have already submitted a prediction for this over"
        )
    except Exception:
        db.rollback()
        raise

    return prediction


def list_user_predictions(
    db: Session,
    user_id: int,
    match_id: str,
    match_cycle_id: int | None = None,
) -> tuple[Match, list[Prediction]]:
    """Return a match and only the authenticated user's personal predictions."""
    match = db.get(Match, match_id)
    if match is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")

    stmt = select(Prediction).where(
        Prediction.user_id == user_id,
        Prediction.match_id == match_id,
    )
    if match_cycle_id is not None:
        stmt = stmt.where(Prediction.match_cycle_id == match_cycle_id)

    stmt = stmt.order_by(
        Prediction.match_cycle_id.desc(),
        Prediction.innings.asc(),
        Prediction.over_number.asc(),
    )
    predictions = list(db.scalars(stmt).all())
    return match, predictions


def get_prediction_eligibility(
    db: Session,
    user_id: int,
    match_id: str,
) -> PredictionEligibilityResponse:
    """Compute open, started, and already-predicted overs for the active innings."""
    match = db.get(Match, match_id)
    if match is None:
        raise MatchNotFoundError(f"Match '{match_id}' not found")

    ball_overs = set(
        db.scalars(
            select(Ball.over_number)
            .distinct()
            .where(
                Ball.match_id == match.id,
                Ball.match_cycle_id == match.match_cycle_id,
                Ball.innings == match.current_innings,
            )
        ).all()
    )
    completed_overs = set(range(match.legal_balls // BALLS_PER_OVER))
    started_overs = sorted(o for o in (ball_overs | completed_overs) if 0 <= o < MAX_OVERS)
    started_set = set(started_overs)

    predicted_overs = sorted(
        db.scalars(
            select(Prediction.over_number).where(
                Prediction.user_id == user_id,
                Prediction.match_id == match.id,
                Prediction.match_cycle_id == match.match_cycle_id,
                Prediction.innings == match.current_innings,
            )
        ).all()
    )
    predicted_set = set(predicted_overs)

    if match.status == MatchStatus.COMPLETED:
        available_overs: list[int] = []
        can_predict = False
        reason: str | None = "Current match cycle is completed; waiting for next cycle"
    else:
        available_overs = [
            over
            for over in range(MAX_OVERS)
            if over not in started_set and over not in predicted_set
        ]
        can_predict = len(available_overs) > 0
        reason = None if can_predict else "All overs in the current innings are started or already predicted"

    return PredictionEligibilityResponse(
        match_id=match.id,
        match_status=match.status,
        match_cycle_id=match.match_cycle_id,
        current_innings=match.current_innings,
        over_convention="zero_based",
        can_predict=can_predict,
        reason=reason,
        started_overs=started_overs,
        predicted_overs=predicted_overs,
        available_overs=available_overs,
        next_available_over=available_overs[0] if available_overs else None,
    )
