from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.match import Match, MatchStatus

DEMO_MATCH_ID = "demo"


def seed_demo_match(db: Session) -> tuple[Match, bool]:
    """Ensure the 'demo' match exists without modifying an existing match."""
    existing = db.get(Match, DEMO_MATCH_ID)
    if existing is not None:
        return existing, False

    demo_match = Match(
        id=DEMO_MATCH_ID,
        team_a_name="Krikbuzz Strikers",
        team_a_short="KST",
        team_b_name="Coastal Royals",
        team_b_short="CRY",
        status=MatchStatus.UPCOMING,
        current_innings=1,
        batting_team="KST",
        bowling_team="CRY",
        runs=0,
        wickets=0,
        legal_balls=0,
        first_innings_total=None,
        target_score=None,
        latest_seq=0,
        match_cycle_id=1,
        result=None,
    )

    try:
        db.add(demo_match)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(Match, DEMO_MATCH_ID)
        if existing is None:
            raise
        return existing, False

    db.refresh(demo_match)
    return demo_match, True


def main() -> None:
    """CLI entrypoint to seed the demo match idempotently."""
    with SessionLocal() as db:
        match, created = seed_demo_match(db)
        action = "Created" if created else "Already exists (preserved)"
        print(
            f"{action}: match id={match.id}, "
            f"{match.team_a_short} vs {match.team_b_short}, "
            f"status={match.status.value}, latest_seq={match.latest_seq}, "
            f"match_cycle_id={match.match_cycle_id}"
        )


if __name__ == "__main__":
    main()
