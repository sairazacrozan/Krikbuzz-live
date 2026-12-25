from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import random

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.ball import Ball
from app.models.match import Match, MatchStatus
from app.seed import DEMO_MATCH_ID, seed_demo_match
from app.services.scoring_service import OverScoringSummary, score_predictions_for_delivery
from app.simulation.generator import generate_random_delivery_outcome
from app.simulation.rules import (
    DeliveryOutcome,
    apply_delivery_to_match,
    start_new_match_cycle,
)


@dataclass(frozen=True)
class DeliveryResult:
    """Persisted result returned only after the database commit succeeds."""

    ball: Ball
    match: Match
    started_new_cycle: bool
    committed_at: datetime
    scoring_summary: OverScoringSummary | None = None


def ensure_demo_match_seeded(db: Session) -> tuple[Match, bool]:
    """Idempotently ensure the mandatory 'demo' match exists."""
    return seed_demo_match(db)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _claim_or_verify_lease(
    match: Match,
    owner_id: str,
    lease_seconds: float,
) -> bool:
    """Check or claim automatic simulator lease inside a locked Match transaction."""
    now = datetime.now(timezone.utc)
    lease_until = match.simulator_lease_until

    if (
        match.simulator_owner_id is not None
        and match.simulator_owner_id != owner_id
        and lease_until is not None
        and _as_utc(lease_until) > now
    ):
        return False

    match.simulator_owner_id = owner_id
    match.simulator_lease_until = now + timedelta(seconds=lease_seconds)
    return True


def release_simulator_lease(
    db: Session,
    match_id: str,
    owner_id: str,
    lock_timeout_ms: int = 3000,
    statement_timeout_ms: int = 5000,
) -> None:
    """Release automatic simulator ownership on graceful worker shutdown."""
    dialect_name = db.bind.dialect.name if db.bind is not None else ""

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

        stmt = select(Match).where(Match.id == match_id)
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update()

        match = db.scalar(stmt)
        if match is not None and match.simulator_owner_id == owner_id:
            match.simulator_owner_id = None
            match.simulator_lease_until = None
            db.commit()
        else:
            db.rollback()
    except Exception:
        db.rollback()


def generate_next_delivery(
    db: Session,
    match_id: str = DEMO_MATCH_ID,
    outcome: DeliveryOutcome | None = None,
    rng: random.Random | None = None,
    lock_timeout_ms: int = 3000,
    statement_timeout_ms: int = 5000,
    owner_id: str | None = None,
    lease_seconds: float = 10.0,
) -> DeliveryResult | None:
    """Lock the match row, apply one delivery, and commit atomically."""
    dialect_name = db.bind.dialect.name if db.bind is not None else ""

    try:
        if dialect_name == "postgresql":
            safe_lock_ms = f"{max(100, int(lock_timeout_ms))}ms"
            safe_stmt_ms = f"{max(100, int(statement_timeout_ms))}ms"
            db.execute(
                text(
                    "SELECT set_config('lock_timeout', :lock_ms, true), "
                    "set_config('statement_timeout', :stmt_ms, true)"
                ),
                {"lock_ms": safe_lock_ms, "stmt_ms": safe_stmt_ms},
            )

        stmt = select(Match).where(Match.id == match_id)
        if dialect_name == "postgresql":
            stmt = stmt.with_for_update()

        match = db.scalar(stmt)
        if match is None:
            raise LookupError(f"Match '{match_id}' not found")

        if owner_id is not None and not _claim_or_verify_lease(
            match, owner_id=owner_id, lease_seconds=lease_seconds
        ):
            db.rollback()
            return None

        started_new_cycle = False
        if match.status == MatchStatus.COMPLETED:
            start_new_match_cycle(match)
            started_new_cycle = True

        chosen_outcome = (
            outcome
            if outcome is not None
            else generate_random_delivery_outcome(
                is_free_hit=match.is_free_hit,
                rng=rng,
            )
        )

        ball = apply_delivery_to_match(match, chosen_outcome)
        from app.services.ai_cricket_service import (
            generate_factual_ball_commentary,
            snapshot_ball_for_commentary,
        )

        ball.commentary = generate_factual_ball_commentary(
            snapshot_ball_for_commentary(ball, match)
        )
        ball.commentary_source = "pending"
        db.add(ball)
        db.flush()

        scoring_summary = score_predictions_for_delivery(db, ball=ball, match=match)

        db.commit()
        committed_at = datetime.now(timezone.utc)
        _ = (ball.created_at, match.updated_at)
    except Exception:
        db.rollback()
        raise

    return DeliveryResult(
        ball=ball,
        match=match,
        started_new_cycle=started_new_cycle,
        committed_at=committed_at,
        scoring_summary=scoring_summary,
    )
