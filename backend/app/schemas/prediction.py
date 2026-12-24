from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.match import MatchStatus
from app.models.prediction import PredictionBucket, PredictionStatus
from app.simulation.rules import MAX_OVERS


class PredictionCreateRequest(BaseModel):
    """Request body for submitting an over-runs prediction.

    Uses the cricket engine's zero-based over convention (0..19 for a T20
    innings), matching Ball.over_number directly.
    """

    innings: int = Field(ge=1, le=2, description="Target innings (1 or 2)")
    over: int = Field(
        ge=0,
        lt=MAX_OVERS,
        description="Zero-based target over index (0 to 19, matching Ball.over_number)",
    )
    bucket: PredictionBucket = Field(description="Predicted runs bucket: '0-5', '6-10', or '11+'")


class PredictionResponse(BaseModel):
    id: int
    user_id: int
    match_id: str
    match_cycle_id: int
    innings: int
    over_number: int
    bucket: PredictionBucket
    status: PredictionStatus
    points_awarded: int | None
    actual_runs: int | None
    created_at: datetime
    scored_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class PredictionListResponse(BaseModel):
    match_id: str
    current_match_cycle_id: int
    over_convention: str = "zero_based"
    predictions: list[PredictionResponse]


class PredictionEligibilityResponse(BaseModel):
    match_id: str
    match_status: MatchStatus
    match_cycle_id: int
    current_innings: int
    over_convention: str = "zero_based"
    can_predict: bool
    reason: str | None
    started_overs: list[int]
    predicted_overs: list[int]
    available_overs: list[int]
    next_available_over: int | None
