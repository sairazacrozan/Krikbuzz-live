from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.database import get_db
from app.models.user import User
from app.schemas.leaderboard import LeaderboardResponse, PersonalLeaderboardResponse
from app.services.leaderboard_service import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    get_match_leaderboard,
    get_personal_leaderboard_stats,
)
from app.services.prediction_service import MatchNotFoundError

router = APIRouter(
    prefix="/api/matches",
    tags=["Leaderboard"],
)


@router.get(
    "/{match_id}/leaderboard",
    response_model=LeaderboardResponse,
)
def read_match_leaderboard(
    match_id: str,
    match_cycle_id: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
):
    """Public match-cycle leaderboard ordered by points, correct predictions, user_id."""
    try:
        return get_match_leaderboard(
            db,
            match_id=match_id,
            match_cycle_id=match_cycle_id,
            page=page,
            page_size=page_size,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )


@router.get(
    "/{match_id}/leaderboard/me",
    response_model=PersonalLeaderboardResponse,
)
def read_personal_leaderboard_stats(
    match_id: str,
    match_cycle_id: int | None = Query(default=None, ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated user's personal leaderboard rank and prediction statistics."""
    try:
        return get_personal_leaderboard_stats(
            db,
            match_id=match_id,
            user=current_user,
            match_cycle_id=match_cycle_id,
        )
    except MatchNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Match not found",
        )
