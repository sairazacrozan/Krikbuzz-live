"""Real Neon PostgreSQL concurrency & race-condition tests for predictions.

Proves PostgreSQL SELECT FOR UPDATE serialization and unique constraint enforcement
using isolated temporary match and user rows (never touches 'demo').
"""

from concurrent.futures import ThreadPoolExecutor
import threading
import time
import uuid

from sqlalchemy import delete, select

from app.core.security import hash_password
from app.database import SessionLocal
from app.models import ExtraType, Match, MatchStatus, Prediction, PredictionBucket, User, UserRole
from app.schemas.prediction import PredictionCreateRequest
from app.services.prediction_service import (
    DuplicatePredictionError,
    PredictionClosedError,
    create_prediction,
)
from app.simulation import DeliveryOutcome, generate_next_delivery


def run_pg_prediction_concurrency_tests() -> None:
    tag = uuid.uuid4().hex[:10]
    match_id = f"pred_pg_{tag}"
    user_email = f"pred_pg_{tag}@example.com"
    user_id = None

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
            user = User(
                name="PG Concurrency Fan",
                email=user_email,
                password_hash=hash_password("PgPass@123"),
                role=UserRole.FAN,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            user_id = user.id

        # 1. Concurrent duplicate prediction submissions -> 1 succeeds, 5 rejected (409)
        def submit_same_over(_idx: int) -> str:
            with SessionLocal() as thread_db:
                try:
                    create_prediction(
                        thread_db,
                        user_id=user_id,
                        match_id=match_id,
                        data=PredictionCreateRequest(
                            innings=1,
                            over=5,
                            bucket=PredictionBucket.MEDIUM,
                        ),
                    )
                    return "created"
                except DuplicatePredictionError:
                    return "duplicate"

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(submit_same_over, range(6)))

        assert outcomes.count("created") == 1, f"Expected 1 created, got {outcomes}"
        assert outcomes.count("duplicate") == 5, f"Expected 5 duplicate, got {outcomes}"
        print(f"PG concurrent duplicate test passed: {outcomes}")

        # 2. Deterministic PostgreSQL SELECT FOR UPDATE race test:
        #    Simulator holds row lock, commits a WIDE ball as ball 1 of over 0,
        #    while concurrent prediction for over 0 blocks on SELECT FOR UPDATE and must reject!
        lock_acquired = threading.Event()
        prediction_outcome: list[str] = []

        def simulator_holds_lock_then_bowls_wide():
            with SessionLocal() as sim_db:
                sim_db.scalar(
                    select(Match).where(Match.id == match_id).with_for_update()
                )
                lock_acquired.set()
                time.sleep(0.25)
                sim_db.rollback()

            with SessionLocal() as sim_db2:
                # Re-acquire lock and commit a wide ball in over 0
                res = generate_next_delivery(
                    sim_db2,
                    match_id=match_id,
                    outcome=DeliveryOutcome(
                        extra_runs=1,
                        extra_type=ExtraType.WIDE,
                        is_legal_delivery=False,
                    ),
                )
                assert res is not None and res.ball.over_number == 0

        # Better deterministic proof: commit Wide inside the SAME locked tx before releasing lock!
        def simulator_locks_commits_wide():
            from app.simulation.rules import apply_delivery_to_match

            with SessionLocal() as sim_db:
                locked_match = sim_db.scalar(
                    select(Match).where(Match.id == match_id).with_for_update()
                )
                lock_acquired.set()
                time.sleep(0.25)
                ball = apply_delivery_to_match(
                    locked_match,
                    DeliveryOutcome(
                        extra_runs=1,
                        extra_type=ExtraType.WIDE,
                        is_legal_delivery=False,
                    ),
                )
                sim_db.add(ball)
                sim_db.commit()

        def prediction_races_over_0():
            lock_acquired.wait(timeout=5.0)
            with SessionLocal() as pred_db:
                try:
                    create_prediction(
                        pred_db,
                        user_id=user_id,
                        match_id=match_id,
                        data=PredictionCreateRequest(
                            innings=1,
                            over=0,
                            bucket=PredictionBucket.LOW,
                        ),
                    )
                    prediction_outcome.append("accepted")
                except PredictionClosedError:
                    prediction_outcome.append("closed_409")

        t_sim = threading.Thread(target=simulator_locks_commits_wide)
        t_pred = threading.Thread(target=prediction_races_over_0)
        t_sim.start()
        t_pred.start()
        t_sim.join(timeout=10.0)
        t_pred.join(timeout=10.0)

        assert prediction_outcome == ["closed_409"], f"Expected closed_409, got {prediction_outcome}"
        print("PG SELECT FOR UPDATE race test passed: prediction blocked and rejected after first wide committed")

        # 3. Simultaneous racing over overs 1..4
        #    Bowl 6 legal balls to finish over 0 first
        for _ in range(6):
            with SessionLocal() as db:
                generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=1))

        # Race over 1 simultaneously
        def race_sim_over_1():
            with SessionLocal() as db:
                return generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=4))

        def race_pred_over_1():
            with SessionLocal() as db:
                try:
                    p = create_prediction(
                        db,
                        user_id=user_id,
                        match_id=match_id,
                        data=PredictionCreateRequest(
                            innings=1,
                            over=1,
                            bucket=PredictionBucket.HIGH,
                        ),
                    )
                    return ("accepted", p.id)
                except PredictionClosedError:
                    return ("closed_409", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_sim = pool.submit(race_sim_over_1)
            f_pred = pool.submit(race_pred_over_1)
            sim_res = f_sim.result(timeout=10.0)
            pred_res = f_pred.result(timeout=10.0)

        assert sim_res is not None and sim_res.ball.over_number == 1
        assert pred_res[0] in ("accepted", "closed_409")
        print(f"PG simultaneous race over 1 result: sim_seq={sim_res.ball.seq}, pred={pred_res}")
    finally:
        with SessionLocal() as cleanup_db:
            from app.models import Ball

            cleanup_db.execute(delete(Prediction).where(Prediction.match_id == match_id))
            cleanup_db.execute(delete(Ball).where(Ball.match_id == match_id))
            cleanup_db.execute(delete(Match).where(Match.id == match_id))
            if user_id is not None:
                cleanup_db.execute(delete(User).where(User.id == user_id))
            cleanup_db.commit()
        print(f"Cleaned up isolated PG prediction test match {match_id}")


if __name__ == "__main__":
    run_pg_prediction_concurrency_tests()
