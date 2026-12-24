import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import (
    Ball,
    ExtraType,
    Match,
    MatchStatus,
    Prediction,
    PredictionBucket,
    PredictionStatus,
    User,
    UserRole,
)
from app.schemas.prediction import PredictionCreateRequest
from app.seed import seed_demo_match
from app.services.prediction_service import create_prediction
from app.services.scoring_service import (
    calculate_prediction_points,
    determine_actual_bucket,
    reconcile_pending_predictions,
    score_predictions_for_delivery,
)
from app.simulation import DeliveryOutcome, DemoMatchSimulator, generate_next_delivery
from test_auth import call_asgi


class ScoringPureUnitTests(unittest.TestCase):
    """Pure unit tests for bucket boundaries and the 3x3 points matrix."""

    def test_boundary_values_for_buckets(self):
        self.assertEqual(determine_actual_bucket(0), PredictionBucket.LOW)
        self.assertEqual(determine_actual_bucket(5), PredictionBucket.LOW)
        self.assertEqual(determine_actual_bucket(6), PredictionBucket.MEDIUM)
        self.assertEqual(determine_actual_bucket(10), PredictionBucket.MEDIUM)
        self.assertEqual(determine_actual_bucket(11), PredictionBucket.HIGH)
        self.assertEqual(determine_actual_bucket(24), PredictionBucket.HIGH)
        with self.assertRaises(ValueError):
            determine_actual_bucket(-1)

    def test_all_nine_bucket_combinations(self):
        expected = {
            (PredictionBucket.LOW, PredictionBucket.LOW): 10,
            (PredictionBucket.LOW, PredictionBucket.MEDIUM): 3,
            (PredictionBucket.LOW, PredictionBucket.HIGH): 0,
            (PredictionBucket.MEDIUM, PredictionBucket.LOW): 3,
            (PredictionBucket.MEDIUM, PredictionBucket.MEDIUM): 10,
            (PredictionBucket.MEDIUM, PredictionBucket.HIGH): 3,
            (PredictionBucket.HIGH, PredictionBucket.LOW): 0,
            (PredictionBucket.HIGH, PredictionBucket.MEDIUM): 3,
            (PredictionBucket.HIGH, PredictionBucket.HIGH): 10,
        }
        for (pred, actual), pts in expected.items():
            self.assertEqual(calculate_prediction_points(pred, actual), pts)


class ScoringIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Transactional scoring, voiding, idempotency, rollback, and integration tests."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_fks(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
        )

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db

        with self.SessionLocal() as db:
            seed_demo_match(db)
            self.users = []
            for idx, (name, email, role) in enumerate(
                [
                    ("Fan Low", "low@example.com", UserRole.FAN),
                    ("Fan Med", "med@example.com", UserRole.FAN),
                    ("Fan High", "high@example.com", UserRole.FAN),
                    ("Admin User", "admin@example.com", UserRole.ADMIN),
                ]
            ):
                u = User(
                    name=name,
                    email=email,
                    password_hash=hash_password(f"Pass{idx}@123"),
                    role=role,
                )
                db.add(u)
                self.users.append(u)
            db.commit()
            for u in self.users:
                db.refresh(u)
            self.fan_low_id = self.users[0].id
            self.fan_med_id = self.users[1].id
            self.fan_high_id = self.users[2].id
            self.admin_token = create_access_token(self.users[3].id)

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_extras_illegal_deliveries_sixth_ball_and_idempotency(self):
        with self.SessionLocal() as db:
            # Three users predict over 0; fan_low also predicts over 1 (must stay pending)
            p_low = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket=PredictionBucket.LOW))
            p_med = create_prediction(db, self.fan_med_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket=PredictionBucket.MEDIUM))
            p_high = create_prediction(db, self.fan_high_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket=PredictionBucket.HIGH))
            p_other_over = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=1, bucket=PredictionBucket.HIGH))

            # Deliver 5 legal balls + 2 illegal extras (wide + no-ball) -> over 0 is NOT complete yet!
            # Runs so far: 1 (wide) + 2 (nb: 1 bat + 1 nb) + 1 (bye) + 1 (leg-bye) + 1 + 0 + 0 = 6 runs
            deliveries = [
                DeliveryOutcome(extra_runs=1, extra_type=ExtraType.WIDE, is_legal_delivery=False),
                DeliveryOutcome(runs_off_bat=1, extra_runs=1, extra_type=ExtraType.NO_BALL, is_legal_delivery=False),
                DeliveryOutcome(extra_runs=1, extra_type=ExtraType.BYE),
                DeliveryOutcome(extra_runs=1, extra_type=ExtraType.LEG_BYE),
                DeliveryOutcome(runs_off_bat=1),
                DeliveryOutcome(runs_off_bat=0),
                DeliveryOutcome(runs_off_bat=0),
            ]
            for outcome in deliveries:
                res = generate_next_delivery(db, match_id="demo", outcome=outcome)
                self.assertIsNone(res.scoring_summary)

            db.refresh(p_low)
            self.assertEqual(p_low.status, PredictionStatus.PENDING)

            # 6th legal delivery (2 runs) -> total over 0 runs = 8 ("6-10")
            sixth = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=2))
            self.assertIsNotNone(sixth.scoring_summary)
            self.assertEqual(sixth.scoring_summary.completed_over, 0)
            self.assertEqual(sixth.scoring_summary.actual_runs, 8)
            self.assertEqual(sixth.scoring_summary.actual_bucket, PredictionBucket.MEDIUM)
            self.assertEqual(sixth.scoring_summary.predictions_scored, 3)

            for p in (p_low, p_med, p_high, p_other_over):
                db.refresh(p)

            self.assertEqual(p_low.status, PredictionStatus.SCORED)
            self.assertEqual(p_low.actual_runs, 8)
            self.assertEqual(p_low.points_awarded, 3)
            self.assertIsNotNone(p_low.scored_at)

            self.assertEqual(p_med.points_awarded, 10)
            self.assertEqual(p_high.points_awarded, 3)
            self.assertEqual(p_other_over.status, PredictionStatus.PENDING)

            # Idempotency: repeated scoring / reconcile must not modify existing scored rows
            orig_scored_at = p_med.scored_at
            repeat = score_predictions_for_delivery(db, sixth.ball, sixth.match)
            self.assertEqual(repeat.predictions_scored, 0)
            rec = reconcile_pending_predictions(db, match_id="demo")
            self.assertEqual(rec["predictions_scored"], 0)
            db.refresh(p_med)
            self.assertEqual(p_med.points_awarded, 10)
            self.assertEqual(p_med.scored_at, orig_scored_at)

    def test_completed_final_over_all_out_partial_over_and_innings_transition(self):
        with self.SessionLocal() as db:
            # Bowl 4 wickets in over 0 (1 over not yet completed -> let's complete over 0 with 4 wickets + 2 dots = 0 runs)
            for i in range(6):
                outcome = DeliveryOutcome(is_wicket=True, wicket_type="bowled") if i < 4 else DeliveryOutcome(runs_off_bat=0)
                generate_next_delivery(db, match_id="demo", outcome=outcome)

            # Predict over 1 (will be partial over when 10th wicket falls on ball 6? No: let's test BOTH!)
            # First test: over 1 ends on 6th legal ball with 10th wicket -> over 1 IS completed (scored), over 2..19 voided!
            p_over1 = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=1, bucket=PredictionBucket.LOW))
            p_over5 = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=5, bucket=PredictionBucket.MEDIUM))

            for i in range(6):
                outcome = DeliveryOutcome(is_wicket=True, wicket_type="caught") if i < 6 else DeliveryOutcome(runs_off_bat=0)
                res = generate_next_delivery(db, match_id="demo", outcome=outcome)

            # Match transitioned to innings 2, while ball.innings was 1 and over 1 completed 6 legal balls!
            self.assertEqual(res.match.current_innings, 2)
            self.assertIsNotNone(res.scoring_summary)
            self.assertTrue(res.scoring_summary.innings_completed)
            self.assertEqual(res.scoring_summary.completed_over, 1)
            self.assertEqual(res.scoring_summary.predictions_scored, 1)
            self.assertEqual(res.scoring_summary.predictions_voided, 1)

            db.refresh(p_over1)
            db.refresh(p_over5)
            self.assertEqual(p_over1.status, PredictionStatus.SCORED)
            self.assertEqual(p_over1.actual_runs, 0)
            self.assertEqual(p_over1.points_awarded, 10)
            self.assertEqual(p_over5.status, PredictionStatus.VOID)
            self.assertIsNone(p_over5.actual_runs)
            self.assertEqual(p_over5.points_awarded, 0)
            self.assertIsNotNone(p_over5.scored_at)

            # Now in Innings 2 (target=1): predict over 0 and over 3; win chase on 1st ball (partial over 0!)
            p_inn2_over0 = create_prediction(db, self.fan_med_id, "demo", PredictionCreateRequest(innings=2, over=0, bucket=PredictionBucket.LOW))
            p_inn2_over3 = create_prediction(db, self.fan_med_id, "demo", PredictionCreateRequest(innings=2, over=3, bucket=PredictionBucket.HIGH))

            chase_win = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))
            self.assertEqual(chase_win.match.status, MatchStatus.COMPLETED)
            self.assertIsNotNone(chase_win.scoring_summary)
            self.assertIsNone(chase_win.scoring_summary.completed_over)
            self.assertEqual(chase_win.scoring_summary.predictions_scored, 0)
            self.assertEqual(chase_win.scoring_summary.predictions_voided, 2)

            db.refresh(p_inn2_over0)
            db.refresh(p_inn2_over3)
            # Partial over 0 retains actual_runs=4 and is voided with 0 pts
            self.assertEqual(p_inn2_over0.status, PredictionStatus.VOID)
            self.assertEqual(p_inn2_over0.actual_runs, 4)
            self.assertEqual(p_inn2_over0.points_awarded, 0)
            # Unplayed over 3 has actual_runs=None and is voided with 0 pts
            self.assertEqual(p_inn2_over3.status, PredictionStatus.VOID)
            self.assertIsNone(p_inn2_over3.actual_runs)
            self.assertEqual(p_inn2_over3.points_awarded, 0)

            # Cycle 2 starts cleanly and preserves all cycle 1 predictions untouched
            cycle2_ball1 = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))
            self.assertEqual(cycle2_ball1.match.match_cycle_id, 2)
            p_cycle2 = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=1, bucket=PredictionBucket.LOW))
            self.assertEqual(p_cycle2.match_cycle_id, 2)
            self.assertEqual(p_cycle2.status, PredictionStatus.PENDING)
            db.refresh(p_over1)
            self.assertEqual(p_over1.status, PredictionStatus.SCORED)

    def test_all_out_mid_over_voids_partial_over_and_unplayed(self):
        with self.SessionLocal() as db:
            # Bowl 6 dots in over 0, then 5 wickets? Easier: 9 wickets across 2 overs, then 10th wicket on ball 2 of over 2
            for _ in range(9):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"))
            # 3 more dots to finish over 1 (legal_balls=12, over 2 unstarted)
            for _ in range(3):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=0))

            p_partial = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=2, bucket=PredictionBucket.LOW))
            p_future = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=6, bucket=PredictionBucket.HIGH))

            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=2))
            all_out = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(is_wicket=True, wicket_type="lbw"))
            self.assertEqual(all_out.match.current_innings, 2)

            db.refresh(p_partial)
            db.refresh(p_future)
            self.assertEqual(p_partial.status, PredictionStatus.VOID)
            self.assertEqual(p_partial.actual_runs, 2)
            self.assertEqual(p_partial.points_awarded, 0)
            self.assertEqual(p_future.status, PredictionStatus.VOID)
            self.assertIsNone(p_future.actual_runs)
            self.assertEqual(p_future.points_awarded, 0)

    def test_rollback_reverts_prediction_scoring_atomically(self):
        with self.SessionLocal() as db:
            p = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket=PredictionBucket.LOW))
            for _ in range(5):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=0))

            with patch.object(db, "commit", side_effect=RuntimeError("simulated commit error")):
                with self.assertRaises(RuntimeError):
                    generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))

            db.refresh(p)
            self.assertEqual(p.status, PredictionStatus.PENDING)
            self.assertIsNone(p.points_awarded)
            self.assertIsNone(p.actual_runs)

    async def test_auto_simulator_and_admin_endpoint_trigger_scoring(self):
        with self.SessionLocal() as db:
            p = create_prediction(db, self.fan_low_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket=PredictionBucket.LOW))
            p_id = p.id

        # 5 deliveries via automatic simulator
        sim = DemoMatchSimulator(
            session_factory=self.SessionLocal,
            engine=self.engine,
            interval_seconds=0.1,
        )
        for _ in range(5):
            sim.run_once_sync()

        with self.SessionLocal() as db:
            row = db.get(Prediction, p_id)
            # Might already be scored if an illegal delivery happened? No, 5 ticks with random could include wides -> legal < 6 -> still pending!
            # Force remaining legal balls via admin endpoint until over 0 completes
            while True:
                demo = db.get(Match, "demo")
                if demo.legal_balls >= 6:
                    break
                st, _, _ = await call_asgi(
                    "POST",
                    "/api/matches/demo/simulate",
                    headers={"Authorization": f"Bearer {self.admin_token}"},
                )
                self.assertEqual(st, 200)
                db.expire_all()

            scored_row = db.get(Prediction, p_id)
            self.assertEqual(scored_row.status, PredictionStatus.SCORED)
            self.assertIsNotNone(scored_row.actual_runs)
            self.assertIn(scored_row.points_awarded, (0, 3, 10))


if __name__ == "__main__":
    unittest.main()
