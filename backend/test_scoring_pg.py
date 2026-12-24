"""Real Neon PostgreSQL concurrency & 50/1000-prediction scoring benchmark.

Uses isolated temporary match and user rows (never touches 'demo') and cleans up.
"""

from concurrent.futures import ThreadPoolExecutor
import time
import uuid

from sqlalchemy import delete, select

from app.core.security import hash_password
from app.database import SessionLocal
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
from app.schemas.prediction import PredictionCreateRequest
from app.services import scoring_service
from app.services.prediction_service import create_prediction
from app.services.scoring_service import reconcile_pending_predictions
import app.simulation.service as sim_service
from app.simulation import DeliveryOutcome, generate_next_delivery


def _create_temp_users(db, count: int, prefix: str) -> list[int]:
    pw_hash = hash_password("BenchPass@123")
    users = [
        User(
            name=f"Score Fan {i}",
            email=f"{prefix}_{i}@example.com",
            password_hash=pw_hash,
            role=UserRole.FAN,
        )
        for i in range(count)
    ]
    db.add_all(users)
    db.flush()
    return [u.id for u in users]


def _benchmark_over_scoring(
    match_id: str,
    user_ids: list[int],
    over_number: int,
    runs_per_ball: list[int],
    expected_total_scored: int | None = None,
) -> dict:
    # Bulk insert pending predictions for over_number
    with SessionLocal() as db:
        buckets = [PredictionBucket.LOW, PredictionBucket.MEDIUM, PredictionBucket.HIGH]
        preds = [
            Prediction(
                user_id=uid,
                match_id=match_id,
                match_cycle_id=1,
                innings=1,
                over_number=over_number,
                bucket=buckets[idx % 3],
                status=PredictionStatus.PENDING,
            )
            for idx, uid in enumerate(user_ids)
        ]
        db.add_all(preds)
        db.commit()

    # Bowl 5 legal deliveries and measure baseline transaction duration without scoring
    non_scoring_tx_ms: list[float] = []
    for r in runs_per_ball[:5]:
        with SessionLocal() as db:
            t_b = time.perf_counter()
            generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=r))
            non_scoring_tx_ms.append((time.perf_counter() - t_b) * 1000.0)

    # Measure 6th legal delivery (both pure scoring_service duration and total DB tx duration)
    scoring_durations_ms: list[float] = []
    orig_scorer = sim_service.score_predictions_for_delivery

    def _timed_scorer(db, *, ball, match, scored_at=None):
        ts0 = time.perf_counter()
        try:
            return orig_scorer(db, ball=ball, match=match, scored_at=scored_at)
        finally:
            scoring_durations_ms.append((time.perf_counter() - ts0) * 1000.0)

    sim_service.score_predictions_for_delivery = _timed_scorer
    try:
        with SessionLocal() as db:
            t0 = time.perf_counter()
            res = generate_next_delivery(
                db,
                match_id=match_id,
                outcome=DeliveryOutcome(runs_off_bat=runs_per_ball[5]),
            )
            tx_ms = (time.perf_counter() - t0) * 1000.0
    finally:
        sim_service.score_predictions_for_delivery = orig_scorer

    expected = len(user_ids) if expected_total_scored is None else expected_total_scored
    assert res is not None and res.scoring_summary is not None
    assert res.scoring_summary.predictions_scored == expected, (
        f"Expected {expected}, got {res.scoring_summary.predictions_scored}"
    )
    return {
        "prediction_count": expected,
        "over_number": over_number,
        "actual_runs": res.scoring_summary.actual_runs,
        "actual_bucket": res.scoring_summary.actual_bucket.value,
        "scoring_duration_ms": round(scoring_durations_ms[0], 2),
        "tx_including_scoring_ms": round(tx_ms, 2),
        "avg_non_scoring_tx_ms": round(sum(non_scoring_tx_ms) / len(non_scoring_tx_ms), 2),
    }


def run_pg_scoring_verification() -> None:
    tag = uuid.uuid4().hex[:8]
    match_id = f"score_pg_{tag}"
    user_ids: list[int] = []

    try:
        with SessionLocal() as db:
            db.add(
                Match(
                    id=match_id,
                    team_a_name="Krikbuzz Strikers",
                    team_a_short="KST",
                    team_b_name="Coastal Royals",
                    team_b_short="CRY",
                    status=MatchStatus.LIVE,
                    current_innings=1,
                    batting_team="KST",
                    bowling_team="CRY",
                )
            )
            user_ids = _create_temp_users(db, 1000, f"bench_{tag}")
            db.commit()

        # 1. Benchmark 50 predictions scored in Over 0 (total 8 runs -> '6-10')
        bench_50 = _benchmark_over_scoring(match_id, user_ids[:50], over_number=0, runs_per_ball=[1, 2, 1, 0, 2, 2])
        print("Neon 50-prediction scoring benchmark:", bench_50)

        # Capture before/after example rows from Over 1
        with SessionLocal() as db:
            p_before = create_prediction(
                db,
                user_ids[0],
                match_id,
                PredictionCreateRequest(innings=1, over=1, bucket=PredictionBucket.HIGH),
            )
            print(
                "Sample Prediction BEFORE scoring:",
                {
                    "id": p_before.id,
                    "over_number": p_before.over_number,
                    "bucket": p_before.bucket.value,
                    "status": p_before.status.value,
                    "actual_runs": p_before.actual_runs,
                    "points_awarded": p_before.points_awarded,
                    "scored_at": None,
                },
            )

        # 2. Benchmark 999 more + 1 existing = 1000 predictions scored in Over 1 (total 14 runs -> '11+')
        bench_1000 = _benchmark_over_scoring(
            match_id,
            user_ids[1:],
            over_number=1,
            runs_per_ball=[4, 1, 2, 1, 0, 6],
            expected_total_scored=1000,
        )
        print("Neon 1000-prediction scoring benchmark:", bench_1000)

        # 2b. Measure simulated 2.0s cadence inter-delivery intervals across an over-scoring tick
        with SessionLocal() as db:
            preds_over2_pace = [
                Prediction(
                    user_id=uid,
                    match_id=match_id,
                    match_cycle_id=1,
                    innings=1,
                    over_number=3,
                    bucket=PredictionBucket.MEDIUM,
                    status=PredictionStatus.PENDING,
                )
                for uid in user_ids[:50]
            ]
            db.add_all(preds_over2_pace)
            db.commit()

        with SessionLocal() as db:
            p_after = db.scalar(
                select(Prediction).where(
                    Prediction.user_id == user_ids[0],
                    Prediction.match_id == match_id,
                    Prediction.over_number == 1,
                )
            )
            print(
                "Sample Prediction AFTER scoring:",
                {
                    "id": p_after.id,
                    "over_number": p_after.over_number,
                    "bucket": p_after.bucket.value,
                    "status": p_after.status.value,
                    "actual_runs": p_after.actual_runs,
                    "points_awarded": p_after.points_awarded,
                    "scored_at": p_after.scored_at.isoformat() if p_after.scored_at else None,
                },
            )

        # 3. Real PostgreSQL concurrency test: concurrent delivery + concurrent reconcile + prediction
        with SessionLocal() as db:
            create_prediction(
                db,
                user_ids[0],
                match_id,
                PredictionCreateRequest(innings=1, over=2, bucket=PredictionBucket.LOW),
            )
        for _ in range(5):
            with SessionLocal() as db:
                generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=0))

        def do_sixth_ball():
            with SessionLocal() as db:
                return generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=1))

        def do_reconcile():
            with SessionLocal() as db:
                return reconcile_pending_predictions(db, match_id=match_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_sixth_ball)
            f2 = pool.submit(do_reconcile)
            r_ball = f1.result(timeout=15.0)
            r_rec = f2.result(timeout=15.0)

        with SessionLocal() as db:
            p2 = db.scalar(
                select(Prediction).where(
                    Prediction.user_id == user_ids[0],
                    Prediction.match_id == match_id,
                    Prediction.over_number == 2,
                )
            )
            assert p2.status == PredictionStatus.SCORED
            assert p2.actual_runs == 1
            assert p2.points_awarded == 10
            # Total scored across delivery + reconcile must equal 1 (no double scoring)
            total_scored = r_ball.scoring_summary.predictions_scored + r_rec["predictions_scored"]
            assert total_scored == 1, f"Expected total_scored == 1, got {total_scored}"
            print(
                f"PG concurrent delivery + reconcile passed: "
                f"delivery_scored={r_ball.scoring_summary.predictions_scored}, "
                f"reconcile_scored={r_rec['predictions_scored']}"
            )

        # 4. Measure 2.0s cadence inter-delivery intervals across Over 3 (including the 6th ball scoring 50 predictions)
        commit_times: list[float] = []
        for idx in range(7):
            tick_start = time.monotonic()
            with SessionLocal() as db:
                res_tick = generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=1))
            commit_times.append(time.monotonic())
            if idx == 5:
                assert res_tick.scoring_summary is not None
                assert res_tick.scoring_summary.predictions_scored == 50
            if idx < 6:
                elapsed = time.monotonic() - tick_start
                if elapsed < 2.0:
                    time.sleep(2.0 - elapsed)

        intervals = [round(commit_times[i] - commit_times[i - 1], 3) for i in range(1, len(commit_times))]
        print("Neon 2.0s cadence inter-delivery intervals (s, index 4->5 scores 50 predictions):", intervals)
    finally:
        with SessionLocal() as cleanup_db:
            cleanup_db.execute(delete(Prediction).where(Prediction.match_id == match_id))
            cleanup_db.execute(delete(Ball).where(Ball.match_id == match_id))
            cleanup_db.execute(delete(Match).where(Match.id == match_id))
            if user_ids:
                cleanup_db.execute(delete(User).where(User.id.in_(user_ids)))
            cleanup_db.commit()
        print(f"Cleaned up isolated PG scoring benchmark {match_id}")


if __name__ == "__main__":
    run_pg_scoring_verification()
