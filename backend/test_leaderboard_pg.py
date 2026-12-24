"""Real Neon PostgreSQL leaderboard aggregation benchmark & EXPLAIN ANALYZE inspection.

Tests 50 and 1,000 participants on an isolated temporary match (never touches 'demo')
and cleans up all temporary rows in finally.
"""

import time
import uuid

from sqlalchemy import delete, event, text

from app.core.security import hash_password
from app.database import SessionLocal, engine
from app.models import (
    Ball,
    Match,
    MatchStatus,
    Prediction,
    PredictionBucket,
    PredictionStatus,
    User,
    UserRole,
)
from app.services.leaderboard_service import (
    get_match_leaderboard,
    get_personal_leaderboard_stats,
)


def _measure_leaderboard_call(match_id: str, page: int, page_size: int) -> dict:
    sql_timings_ms: list[float] = []
    pending_start: list[float] = []

    def before_exec(_conn, _cursor, _stmt, _params, _ctx, _many):
        pending_start.append(time.perf_counter())

    def after_exec(_conn, _cursor, _stmt, _params, _ctx, _many):
        if pending_start:
            sql_timings_ms.append((time.perf_counter() - pending_start.pop()) * 1000.0)

    event.listen(engine, "before_cursor_execute", before_exec)
    event.listen(engine, "after_cursor_execute", after_exec)
    try:
        with SessionLocal() as db:
            t0 = time.perf_counter()
            res = get_match_leaderboard(db, match_id=match_id, page=page, page_size=page_size)
            total_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        event.remove(engine, "before_cursor_execute", before_exec)
        event.remove(engine, "after_cursor_execute", after_exec)

    return {
        "total_participants": res.total_participants,
        "entries_returned": len(res.entries),
        "total_pages": res.pagination.total_pages,
        "db_queries": len(sql_timings_ms),
        "sql_duration_ms": round(sum(sql_timings_ms), 2),
        "service_total_ms": round(total_ms, 2),
    }


def _run_explain_analyze(match_id: str, match_cycle_id: int) -> list[str]:
    sql = text(
        """
        EXPLAIN (ANALYZE, BUFFERS)
        WITH scored_leaderboard_agg AS (
            SELECT
                predictions.user_id AS user_id,
                users.name AS display_name,
                coalesce(sum(predictions.points_awarded), 0) AS total_points,
                count(predictions.id) AS total_scored,
                coalesce(sum(CASE WHEN predictions.points_awarded = 10 THEN 1 ELSE 0 END), 0) AS correct_predictions,
                coalesce(sum(CASE WHEN predictions.points_awarded = 3 THEN 1 ELSE 0 END), 0) AS adjacent_predictions,
                coalesce(sum(CASE WHEN predictions.points_awarded = 0 THEN 1 ELSE 0 END), 0) AS incorrect_predictions,
                max(predictions.scored_at) AS last_scored_at
            FROM predictions
            JOIN users ON users.id = predictions.user_id
            WHERE predictions.match_id = :match_id
              AND predictions.match_cycle_id = :match_cycle_id
              AND predictions.status = 'scored'
            GROUP BY predictions.user_id, users.name
        )
        SELECT
            user_id,
            display_name,
            total_points,
            total_scored,
            correct_predictions,
            adjacent_predictions,
            incorrect_predictions,
            rank() OVER (ORDER BY total_points DESC, correct_predictions DESC) AS rank,
            count(*) OVER () AS total_participants
        FROM scored_leaderboard_agg
        ORDER BY total_points DESC, correct_predictions DESC, user_id ASC
        LIMIT 20 OFFSET 0
        """
    )
    with SessionLocal() as db:
        rows = db.execute(sql, {"match_id": match_id, "match_cycle_id": match_cycle_id}).all()
    return [row[0] for row in rows]


def run_pg_leaderboard_benchmark() -> None:
    tag = uuid.uuid4().hex[:8]
    match_50 = f"lb50_{tag}"
    match_1000 = f"lb1k_{tag}"
    user_ids: list[int] = []

    try:
        with SessionLocal() as db:
            db.add_all(
                [
                    Match(
                        id=match_50,
                        team_a_name="Krikbuzz Strikers",
                        team_a_short="KST",
                        team_b_name="Coastal Royals",
                        team_b_short="CRY",
                        status=MatchStatus.LIVE,
                        current_innings=1,
                        batting_team="KST",
                        bowling_team="CRY",
                    ),
                    Match(
                        id=match_1000,
                        team_a_name="Krikbuzz Strikers",
                        team_a_short="KST",
                        team_b_name="Coastal Royals",
                        team_b_short="CRY",
                        status=MatchStatus.LIVE,
                        current_innings=1,
                        batting_team="KST",
                        bowling_team="CRY",
                    ),
                ]
            )
            pw_hash = hash_password("BenchPass@123")
            users = [
                User(
                    name=f"LB Fan {i}",
                    email=f"lbbench_{tag}_{i}@example.com",
                    password_hash=pw_hash,
                    role=UserRole.FAN,
                )
                for i in range(1000)
            ]
            db.add_all(users)
            db.flush()
            user_ids = [u.id for u in users]

            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            buckets = [PredictionBucket.LOW, PredictionBucket.MEDIUM, PredictionBucket.HIGH]
            points = [10, 3, 0]

            # 50 participants x 3 overs = 150 scored rows
            preds_50 = [
                Prediction(
                    user_id=user_ids[i],
                    match_id=match_50,
                    match_cycle_id=1,
                    innings=1,
                    over_number=ov,
                    bucket=buckets[(i + ov) % 3],
                    status=PredictionStatus.SCORED,
                    points_awarded=points[(i + ov) % 3],
                    actual_runs=4,
                    scored_at=now,
                )
                for i in range(50)
                for ov in range(3)
            ]
            # 1000 participants x 3 overs = 3000 scored rows
            preds_1000 = [
                Prediction(
                    user_id=user_ids[i],
                    match_id=match_1000,
                    match_cycle_id=1,
                    innings=1,
                    over_number=ov,
                    bucket=buckets[(i + ov) % 3],
                    status=PredictionStatus.SCORED,
                    points_awarded=points[(i + ov) % 3],
                    actual_runs=4,
                    scored_at=now,
                )
                for i in range(1000)
                for ov in range(3)
            ]
            db.add_all(preds_50)
            db.add_all(preds_1000)
            db.commit()

        bench_50 = _measure_leaderboard_call(match_50, page=1, page_size=20)
        print("Neon 50-participant leaderboard benchmark:", bench_50)

        bench_1000_p1 = _measure_leaderboard_call(match_1000, page=1, page_size=20)
        print("Neon 1000-participant leaderboard benchmark (page 1):", bench_1000_p1)

        bench_1000_p50 = _measure_leaderboard_call(match_1000, page=50, page_size=20)
        assert bench_1000_p50["entries_returned"] == 20
        assert bench_1000_p50["total_pages"] == 50
        print("Neon 1000-participant pagination check (page 50):", bench_1000_p50)

        # Verify personal stats query on 1000 participants
        with SessionLocal() as db:
            sample_user = db.get(User, user_ids[0])
            t0 = time.perf_counter()
            me_stats = get_personal_leaderboard_stats(db, match_1000, sample_user)
            me_ms = (time.perf_counter() - t0) * 1000.0
            print(
                "Neon 1000-participant personal stats:",
                {
                    "rank": me_stats.rank,
                    "total_points": me_stats.total_points,
                    "accuracy": me_stats.accuracy,
                    "ms": round(me_ms, 2),
                },
            )

        print("\nEXPLAIN (ANALYZE, BUFFERS) for 1000 participants:")
        for line in _run_explain_analyze(match_1000, 1):
            print(" ", line)
    finally:
        with SessionLocal() as cleanup_db:
            cleanup_db.execute(delete(Prediction).where(Prediction.match_id.in_([match_50, match_1000])))
            cleanup_db.execute(delete(Ball).where(Ball.match_id.in_([match_50, match_1000])))
            cleanup_db.execute(delete(Match).where(Match.id.in_([match_50, match_1000])))
            if user_ids:
                cleanup_db.execute(delete(User).where(User.id.in_(user_ids)))
            cleanup_db.commit()
        print(f"Cleaned up isolated PG leaderboard benchmark {match_50}, {match_1000}")


if __name__ == "__main__":
    run_pg_leaderboard_benchmark()
