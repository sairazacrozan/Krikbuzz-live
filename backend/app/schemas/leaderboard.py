from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.simulation.service import DeliveryResult


class LeaderboardEntryResponse(BaseModel):
    """Public competitive ranking row (never exposes email or private data)."""

    user_id: int
    display_name: str
    total_points: int
    total_scored: int
    correct_predictions: int
    adjacent_predictions: int
    incorrect_predictions: int
    accuracy: float
    rank: int

    model_config = ConfigDict(from_attributes=True)


class LeaderboardPaginationResponse(BaseModel):
    """Pagination metadata for leaderboard slices."""

    page: int
    page_size: int
    total_pages: int
    has_next: bool
    has_prev: bool


class LeaderboardResponse(BaseModel):
    """Match-cycle scoped leaderboard response."""

    match_id: str
    match_cycle_id: int
    entries: list[LeaderboardEntryResponse]
    total_participants: int
    pagination: LeaderboardPaginationResponse
    updated_at: datetime


class PersonalLeaderboardResponse(BaseModel):
    """Authenticated user's personal ranking and prediction breakdown."""

    match_id: str
    match_cycle_id: int
    user_id: int
    display_name: str
    rank: int | None
    total_points: int
    total_scored: int
    correct_predictions: int
    adjacent_predictions: int
    incorrect_predictions: int
    pending_predictions: int
    void_predictions: int
    accuracy: float


class WebSocketLeaderboardUpdateEvent(BaseModel):
    """Lightweight WebSocket notification triggering client leaderboard refresh."""

    type: Literal["leaderboard_update"] = "leaderboard_update"
    match_id: str
    match_cycle_id: int
    innings: int
    over_number: int
    delivery_seq: int
    predictions_scored: int
    predictions_voided: int
    reason: Literal["over_scored", "innings_completed", "new_match_cycle"]


def build_leaderboard_update_events(result: DeliveryResult) -> list[dict]:
    """Build lightweight post-commit leaderboard notifications for a delivery result.

    - Emits when scoring/voiding changed prediction statistics (`predictions_scored > 0`
      or `predictions_voided > 0`).
    - Emits when a new match cycle starts so clients know the current leaderboard reset.
    - Emits nothing on ordinary mid-over deliveries or overs with zero predictions.
    """
    events: list[dict] = []
    summary = result.scoring_summary

    if summary is not None and (
        summary.predictions_scored > 0 or summary.predictions_voided > 0
    ):
        reason: Literal["over_scored", "innings_completed"] = (
            "innings_completed" if summary.innings_completed else "over_scored"
        )
        over_number = (
            summary.completed_over
            if summary.completed_over is not None
            else result.ball.over_number
        )
        events.append(
            WebSocketLeaderboardUpdateEvent(
                match_id=summary.match_id,
                match_cycle_id=summary.match_cycle_id,
                innings=summary.innings,
                over_number=over_number,
                delivery_seq=result.ball.seq,
                predictions_scored=summary.predictions_scored,
                predictions_voided=summary.predictions_voided,
                reason=reason,
            ).model_dump(mode="json")
        )

    if result.started_new_cycle:
        events.append(
            WebSocketLeaderboardUpdateEvent(
                match_id=result.match.id,
                match_cycle_id=result.match.match_cycle_id,
                innings=result.ball.innings,
                over_number=result.ball.over_number,
                delivery_seq=result.ball.seq,
                predictions_scored=0,
                predictions_voided=0,
                reason="new_match_cycle",
            ).model_dump(mode="json")
        )

    return events
