from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.models.ball import Ball, ExtraType
from app.models.match import Match, MatchStatus
from app.simulation.rules import (
    calculate_current_run_rate,
    calculate_required_run_rate,
    format_overs,
)
from app.simulation.service import DeliveryResult


class MatchResponse(BaseModel):
    """Public scoreboard and match state (excludes internal simulator lease columns)."""

    id: str
    team_a_name: str
    team_a_short: str
    team_b_name: str
    team_b_short: str
    status: MatchStatus
    match_cycle_id: int
    current_innings: int
    batting_team: str
    bowling_team: str
    runs: int
    wickets: int
    legal_balls: int
    overs: str
    current_run_rate: float
    required_run_rate: float | None
    first_innings_total: int | None
    target_score: int | None
    striker_name: str | None
    non_striker_name: str | None
    current_bowler_name: str | None
    is_free_hit: bool
    latest_seq: int
    result: str | None
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BallResponse(BaseModel):
    """Serialized ball delivery suitable for REST replay and WebSocket broadcast."""

    match_id: str
    seq: int
    match_cycle_id: int
    innings: int
    over_number: int
    ball_in_over: int
    delivery_notation: str
    batter: str
    bowler: str
    runs_off_bat: int
    extra_runs: int
    extra_type: ExtraType | None
    total_runs: int
    is_wicket: bool
    wicket_type: str | None
    dismissed_player: str | None
    is_legal_delivery: bool
    score_runs: int
    score_wickets: int
    score_legal_balls: int
    score_overs: str
    commentary: str | None
    commentary_source: str = "fallback"
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BallReplayResponse(BaseModel):
    balls: list[BallResponse]


class DeliveryEventPayload(BaseModel):
    """Shared event contract for manual simulation REST responses and WebSockets."""

    event: Literal["delivery"] = "delivery"
    started_new_cycle: bool = False
    ball: BallResponse
    match: MatchResponse


class WebSocketBallEvent(BallResponse):
    """WebSocket ball event reusing BallResponse fields with top-level type='ball'."""

    type: Literal["ball"] = "ball"
    committed_at: datetime | None = None
    match: MatchResponse | None = None


def serialize_match(match: Match) -> MatchResponse:
    """Serialize a Match ORM instance using shared cricket calculation helpers."""
    crr = round(calculate_current_run_rate(match.runs, match.legal_balls), 2)
    raw_rrr = calculate_required_run_rate(
        match.target_score,
        match.runs,
        match.legal_balls,
    )
    rrr = round(raw_rrr, 2) if raw_rrr is not None else None

    return MatchResponse(
        id=match.id,
        team_a_name=match.team_a_name,
        team_a_short=match.team_a_short,
        team_b_name=match.team_b_name,
        team_b_short=match.team_b_short,
        status=match.status,
        match_cycle_id=match.match_cycle_id,
        current_innings=match.current_innings,
        batting_team=match.batting_team,
        bowling_team=match.bowling_team,
        runs=match.runs,
        wickets=match.wickets,
        legal_balls=match.legal_balls,
        overs=format_overs(match.legal_balls),
        current_run_rate=crr,
        required_run_rate=rrr,
        first_innings_total=match.first_innings_total,
        target_score=match.target_score,
        striker_name=match.striker_name,
        non_striker_name=match.non_striker_name,
        current_bowler_name=match.current_bowler_name,
        is_free_hit=match.is_free_hit,
        latest_seq=match.latest_seq,
        result=match.result,
        updated_at=match.updated_at,
    )


def serialize_ball(ball: Ball) -> BallResponse:
    """Serialize a Ball ORM instance with formatted delivery and snapshot overs."""
    return BallResponse(
        match_id=ball.match_id,
        seq=ball.seq,
        match_cycle_id=ball.match_cycle_id,
        innings=ball.innings,
        over_number=ball.over_number,
        ball_in_over=ball.ball_in_over,
        delivery_notation=f"{ball.over_number}.{ball.ball_in_over}",
        batter=ball.batter,
        bowler=ball.bowler,
        runs_off_bat=ball.runs_off_bat,
        extra_runs=ball.extra_runs,
        extra_type=ball.extra_type,
        total_runs=ball.total_runs,
        is_wicket=ball.is_wicket,
        wicket_type=ball.wicket_type,
        dismissed_player=ball.dismissed_player,
        is_legal_delivery=ball.is_legal_delivery,
        score_runs=ball.score_runs,
        score_wickets=ball.score_wickets,
        score_legal_balls=ball.score_legal_balls,
        score_overs=format_overs(ball.score_legal_balls),
        commentary=ball.commentary,
        commentary_source=getattr(ball, "commentary_source", "fallback") or "fallback",
        created_at=ball.created_at,
    )


def serialize_delivery_event(result: DeliveryResult) -> DeliveryEventPayload:
    """Serialize a committed DeliveryResult for REST and WebSocket consumers."""
    return DeliveryEventPayload(
        event="delivery",
        started_new_cycle=result.started_new_cycle,
        ball=serialize_ball(result.ball),
        match=serialize_match(result.match),
    )


def serialize_ws_ball_event(
    ball: Ball,
    match: Match | None = None,
    committed_at: datetime | None = None,
) -> dict:
    """Serialize a Ball into the WebSocket JSON contract (omitting match on replay)."""
    ball_data = serialize_ball(ball).model_dump(mode="json")
    payload: dict = {
        "type": "ball",
        **ball_data,
    }
    if committed_at is not None:
        payload["committed_at"] = committed_at.isoformat()
    if match is not None:
        payload["match"] = serialize_match(match).model_dump(mode="json")
    return payload
