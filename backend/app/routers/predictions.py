import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.dependencies import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.prediction import (
    PredictionCreateRequest,
    PredictionEligibilityResponse,
    PredictionListResponse,
    PredictionResponse,
)
from app.services.prediction_service import (
    DuplicatePredictionError,
    MatchNotFoundError,
    PredictionClosedError,
    create_prediction,
    get_prediction_eligibility,
    list_user_predictions,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/matches",
    tags=["Predictions"],
)


@router.post(
    "/{match_id}/predictions",
    response_model=PredictionResponse,
    status_code=status.HTTP_201_CREATED,
)
def submit_prediction(
    match_id: str,
    data: PredictionCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Submit an authenticated over-runs prediction for an unstarted over."""
    try:
        prediction = create_prediction(
            db,
            user_id=current_user.id,
            match_id=match_id,
            data=data,
            lock_timeout_ms=settings.SIMULATOR_LOCK_TIMEOUT_MS,
            statement_timeout_ms=settings.SIMULATOR_STATEMENT_TIMEOUT_MS,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )
    except (PredictionClosedError, DuplicatePredictionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except SQLAlchemyError:
        logger.warning("Database error during prediction submission for match_id=%s", match_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to submit prediction right now. Please try again.",
        )

    return prediction


@router.get(
    "/{match_id}/predictions",
    response_model=PredictionListResponse,
)
def get_my_predictions(
    match_id: str,
    match_cycle_id: int | None = Query(default=None, ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve only the authenticated user's predictions for a match."""
    try:
        match, predictions = list_user_predictions(
            db,
            user_id=current_user.id,
            match_id=match_id,
            match_cycle_id=match_cycle_id,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )

    return PredictionListResponse(
        match_id=match.id,
        current_match_cycle_id=match.match_cycle_id,
        over_convention="zero_based",
        predictions=predictions,
    )


@router.get(
    "/{match_id}/predictions/eligibility",
    response_model=PredictionEligibilityResponse,
)
def check_prediction_eligibility(
    match_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return current prediction eligibility and open overs for the authenticated user."""
    try:
        return get_prediction_eligibility(
            db,
            user_id=current_user.id,
            match_id=match_id,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )
