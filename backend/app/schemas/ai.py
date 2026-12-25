from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_ASK_QUESTION_LENGTH = 300


class AskMatchRequest(BaseModel):
    """Grounded Ask the Match fan question request."""

    question: str = Field(description="Question about the active or completed match (3 to 300 chars)")

    @field_validator("question")
    @classmethod
    def validate_question(cls, value: str) -> str:
        trimmed = value.strip()
        if len(trimmed) < 3:
            raise ValueError("Question must be at least 3 characters.")
        if len(trimmed) > MAX_ASK_QUESTION_LENGTH:
            raise ValueError(
                f"Question cannot exceed {MAX_ASK_QUESTION_LENGTH} characters."
            )
        return trimmed


class AskMatchResponse(BaseModel):
    """Grounded AI answer backed by persisted PostgreSQL match facts."""

    match_id: str
    match_cycle_id: int
    question: str
    answer: str
    grounded_facts: list[str]
    model: str
    verification_status: Literal["verified_ai", "deterministic_fallback"] = "verified_ai"
    answered_at: datetime


class InningsSummaryResponse(BaseModel):
    """Innings or match summary backed by verified scoreboard and ball aggregates."""

    match_id: str
    match_cycle_id: int
    innings: int
    summary: str
    source: Literal["ai", "fallback"]
    stats_snapshot: dict
    generated_at: datetime


class WebSocketCommentaryUpdateEvent(BaseModel):
    """Asynchronous post-commit ball commentary update event."""

    type: Literal["commentary_update"] = "commentary_update"
    match_id: str
    seq: int
    commentary: str
    source: Literal["ai", "fallback"]


class WebSocketInningsSummaryEvent(BaseModel):
    """WebSocket notification carrying an innings or match summary."""

    type: Literal["innings_summary"] = "innings_summary"
    match_id: str
    match_cycle_id: int
    innings: int
    summary: str
    source: Literal["ai", "fallback"]
