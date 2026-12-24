import unittest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import ExtraType, Match, MatchStatus, Prediction, User, UserRole
from app.seed import seed_demo_match
from app.simulation import DeliveryOutcome, generate_next_delivery
from test_auth import call_asgi


class PredictionApiTests(unittest.IsolatedAsyncioTestCase):
    """Isolated SQLite tests for Prediction model, validation, privacy, and cycle rules."""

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
            user_a = User(
                name="Fan Alpha",
                email="alpha@example.com",
                password_hash=hash_password("AlphaPass@123"),
                role=UserRole.FAN,
            )
            user_b = User(
                name="Fan Beta",
                email="beta@example.com",
                password_hash=hash_password("BetaPass@123"),
                role=UserRole.FAN,
            )
            db.add_all([user_a, user_b])
            db.commit()
            db.refresh(user_a)
            db.refresh(user_b)
            self.user_a_id = user_a.id
            self.user_b_id = user_b.id
            self.token_a = create_access_token(user_a.id)
            self.token_b = create_access_token(user_b.id)

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    async def test_submit_prediction_ignores_tampered_fields_and_checks_auth(self):
        # 401 when unauthenticated
        unauth_post, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 5, "bucket": "6-10"},
        )
        self.assertEqual(unauth_post, 401)
        unauth_get, _, _ = await call_asgi("GET", "/api/matches/demo/predictions")
        self.assertEqual(unauth_get, 401)
        unauth_elig, _, _ = await call_asgi("GET", "/api/matches/demo/predictions/eligibility")
        self.assertEqual(unauth_elig, 401)

        # 404 for unknown match
        missing_status, _, _ = await call_asgi(
            "POST",
            "/api/matches/unknown/predictions",
            body={"innings": 1, "over": 5, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(missing_status, 404)

        # 201 valid submission; tampered user_id/points/status ignored
        ok_status, _, ok_data = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={
                "innings": 1,
                "over": 5,
                "bucket": "6-10",
                "user_id": self.user_b_id,
                "points_awarded": 10,
                "status": "scored",
            },
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(ok_status, 201)
        self.assertEqual(ok_data["user_id"], self.user_a_id)
        self.assertEqual(ok_data["match_id"], "demo")
        self.assertEqual(ok_data["match_cycle_id"], 1)
        self.assertEqual(ok_data["innings"], 1)
        self.assertEqual(ok_data["over_number"], 5)
        self.assertEqual(ok_data["bucket"], "6-10")
        self.assertEqual(ok_data["status"], "pending")
        self.assertIsNone(ok_data["points_awarded"])
        self.assertIsNone(ok_data["actual_runs"])
        self.assertIsNone(ok_data["scored_at"])

    async def test_validation_422_and_duplicate_409(self):
        invalid_bodies = [
            {"innings": 1, "over": 5, "bucket": "20+"},
            {"innings": 0, "over": 5, "bucket": "0-5"},
            {"innings": 3, "over": 5, "bucket": "0-5"},
            {"innings": 1, "over": -1, "bucket": "11+"},
            {"innings": 1, "over": 20, "bucket": "11+"},
        ]
        for body in invalid_bodies:
            st, _, _ = await call_asgi(
                "POST",
                "/api/matches/demo/predictions",
                body=body,
                headers={"Authorization": f"Bearer {self.token_a}"},
            )
            self.assertEqual(st, 422, f"Expected 422 for {body}, got {st}")

        first, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 2, "bucket": "0-5"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(first, 201)

        dup, _, dup_data = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 2, "bucket": "11+"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(dup, 409)
        self.assertIn("already submitted", dup_data["detail"].lower())

    async def test_over_started_by_wide_or_noball_or_legal_ball_and_completed_innings(self):
        with self.SessionLocal() as db:
            # First delivery of over 0 is a WIDE (legal_balls stays 0!)
            generate_next_delivery(
                db,
                match_id="demo",
                outcome=DeliveryOutcome(
                    extra_runs=1,
                    extra_type=ExtraType.WIDE,
                    is_legal_delivery=False,
                ),
            )
            demo = db.get(Match, "demo")
            self.assertEqual(demo.legal_balls, 0)

        # Over 0 must be rejected even though legal_balls == 0
        wide_closed, _, wide_data = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 0, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(wide_closed, 409)
        self.assertIn("already started", wide_data["detail"].lower())

        # Eligibility reflects over 0 started and over 1 as next available
        elig_st, _, elig = await call_asgi(
            "GET",
            "/api/matches/demo/predictions/eligibility",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(elig_st, 200)
        self.assertTrue(elig["can_predict"])
        self.assertEqual(elig["over_convention"], "zero_based")
        self.assertEqual(elig["started_overs"], [0])
        self.assertEqual(elig["next_available_over"], 1)

        # Complete over 0 (6 legal balls), then bowl a NO_BALL as first ball of over 1
        with self.SessionLocal() as db:
            for _ in range(6):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))
            generate_next_delivery(
                db,
                match_id="demo",
                outcome=DeliveryOutcome(
                    extra_runs=1,
                    extra_type=ExtraType.NO_BALL,
                    is_legal_delivery=False,
                ),
            )

        nb_closed, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 1, "bucket": "0-5"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(nb_closed, 409)

        # Future over 2 in innings 1 is open
        future_ok, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 2, "bucket": "11+"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(future_ok, 201)

        # Innings 2 not started yet -> 409
        future_inn, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 2, "over": 0, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(future_inn, 409)

        # Clear the free-hit with a legal dot ball, then advance match to Innings 2
        with self.SessionLocal() as db:
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=0))
            for _ in range(10):
                generate_next_delivery(
                    db,
                    match_id="demo",
                    outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
                )
            demo = db.get(Match, "demo")
            self.assertEqual(demo.current_innings, 2)

        completed_inn, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 10, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(completed_inn, 409)

        # Innings 2 over 0 is open now
        inn2_ok, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 2, "over": 0, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(inn2_ok, 201)

    async def test_user_privacy_and_new_match_cycle_preservation(self):
        # User A and User B both predict innings 1 over 3 in cycle 1
        st_a, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 3, "bucket": "0-5"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        st_b, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 3, "bucket": "11+"},
            headers={"Authorization": f"Bearer {self.token_b}"},
        )
        self.assertEqual(st_a, 201)
        self.assertEqual(st_b, 201)

        # Retrieval enforces strict per-user privacy
        list_a_st, _, list_a = await call_asgi(
            "GET",
            "/api/matches/demo/predictions",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        list_b_st, _, list_b = await call_asgi(
            "GET",
            "/api/matches/demo/predictions",
            headers={"Authorization": f"Bearer {self.token_b}"},
        )
        self.assertEqual(list_a_st, 200)
        self.assertEqual(list_b_st, 200)
        self.assertEqual(len(list_a["predictions"]), 1)
        self.assertEqual(len(list_b["predictions"]), 1)
        self.assertEqual(list_a["predictions"][0]["bucket"], "0-5")
        self.assertEqual(list_b["predictions"][0]["bucket"], "11+")

        # Complete cycle 1 -> COMPLETED rejects predictions
        with self.SessionLocal() as db:
            demo = db.get(Match, "demo")
            demo.status = MatchStatus.COMPLETED
            demo.result = "Match tied"
            db.commit()

        comp_st, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 4, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(comp_st, 409)

        elig_comp_st, _, elig_comp = await call_asgi(
            "GET",
            "/api/matches/demo/predictions/eligibility",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(elig_comp_st, 200)
        self.assertFalse(elig_comp["can_predict"])

        # Advance to cycle 2 (simulate 1st ball of over 0 -> over 3 still open in cycle 2)
        with self.SessionLocal() as db:
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))
            demo = db.get(Match, "demo")
            self.assertEqual(demo.match_cycle_id, 2)

        cycle2_st, _, cycle2_pred = await call_asgi(
            "POST",
            "/api/matches/demo/predictions",
            body={"innings": 1, "over": 3, "bucket": "6-10"},
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(cycle2_st, 201)
        self.assertEqual(cycle2_pred["match_cycle_id"], 2)

        # Previous cycle prediction is preserved alongside cycle 2 prediction
        all_a_st, _, all_a = await call_asgi(
            "GET",
            "/api/matches/demo/predictions",
            headers={"Authorization": f"Bearer {self.token_a}"},
        )
        self.assertEqual(all_a_st, 200)
        self.assertEqual(
            [(p["match_cycle_id"], p["over_number"]) for p in all_a["predictions"]],
            [(2, 3), (1, 3)],
        )


if __name__ == "__main__":
    unittest.main()
