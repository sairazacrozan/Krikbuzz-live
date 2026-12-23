from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Match, MatchStatus, User, UserRole
from app.seed import seed_demo_match
from app.simulation import DeliveryOutcome, generate_next_delivery
from test_auth import call_asgi


class MatchApiTests(unittest.IsolatedAsyncioTestCase):
    """Isolated API tests for GET /api/matches, ball replay, and POST /simulate."""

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
            fan = User(
                name="Cricket Fan",
                email="fan@example.com",
                password_hash=hash_password("FanPassword@123"),
                role=UserRole.FAN,
            )
            admin = User(
                name="Cricket Admin",
                email="admin@example.com",
                password_hash=hash_password("AdminPassword@123"),
                role=UserRole.ADMIN,
            )
            db.add_all([fan, admin])
            db.commit()
            db.refresh(fan)
            db.refresh(admin)
            self.fan_token = create_access_token(fan.id)
            self.admin_token = create_access_token(admin.id)

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    async def test_list_matches_and_run_rates_hide_internal_leases(self):
        with self.SessionLocal() as db:
            demo = db.get(Match, "demo")
            demo.simulator_owner_id = "secret-worker-owner"
            demo.simulator_lease_until = datetime.now(timezone.utc) + timedelta(seconds=10)
            db.commit()

        # Before any ball: CRR=0.0, RRR=None
        status_code, _, data = await call_asgi("GET", "/api/matches")
        self.assertEqual(status_code, 200)
        self.assertEqual(len(data), 1)
        m = data[0]
        self.assertEqual(m["id"], "demo")
        self.assertEqual(m["overs"], "0.0")
        self.assertEqual(m["current_run_rate"], 0.0)
        self.assertIsNone(m["required_run_rate"])
        self.assertNotIn("simulator_owner_id", m)
        self.assertNotIn("simulator_lease_until", m)

        # Simulate chase state: 100 target, currently 40/1 after 30 legal balls (5.0 overs)
        with self.SessionLocal() as db:
            demo = db.get(Match, "demo")
            demo.status = MatchStatus.LIVE
            demo.current_innings = 2
            demo.first_innings_total = 99
            demo.target_score = 100
            demo.runs = 40
            demo.wickets = 1
            demo.legal_balls = 30
            db.commit()

        status_code2, _, data2 = await call_asgi("GET", "/api/matches")
        self.assertEqual(status_code2, 200)
        m2 = data2[0]
        self.assertEqual(m2["overs"], "5.0")
        self.assertEqual(m2["current_run_rate"], 8.0)
        # 60 runs remaining in 90 balls = 4.00 RRR
        self.assertEqual(m2["required_run_rate"], 4.0)

    async def test_ball_replay_ordering_across_innings_and_cycles(self):
        with self.SessionLocal() as db:
            # Bowl 10 wickets in innings 1 (ends innings 1, transitions Match to innings 2)
            for idx in range(10):
                outcome = (
                    DeliveryOutcome(runs_off_bat=4)
                    if idx == 0
                    else DeliveryOutcome(is_wicket=True, wicket_type="bowled")
                )
                if idx == 9:
                    # Take 9th wicket above, now 10th wicket
                    pass
                generate_next_delivery(db, match_id="demo", outcome=outcome)
            # 1 more wicket completes 10 wickets (ball seq 11)
            generate_next_delivery(
                db,
                match_id="demo",
                outcome=DeliveryOutcome(is_wicket=True, wicket_type="caught"),
            )
            # Now in innings 2, chase target (5 runs) with a 6 -> match COMPLETED
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=6))
            # Next delivery starts cycle 2 (seq 13)
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))

        # Replay all since=0
        status_code, _, replay = await call_asgi("GET", "/api/matches/demo/balls?since=0")
        self.assertEqual(status_code, 200)
        balls = replay["balls"]
        self.assertEqual([b["seq"] for b in balls], list(range(1, 14)))

        # Verify final ball of Innings 1 (seq=11) retains Innings 1 snapshot (4/10, 11b)
        inn1_final = balls[10]
        self.assertEqual(inn1_final["seq"], 11)
        self.assertEqual(inn1_final["innings"], 1)
        self.assertEqual(inn1_final["score_runs"], 4)
        self.assertEqual(inn1_final["score_wickets"], 10)
        self.assertEqual(inn1_final["score_legal_balls"], 11)
        self.assertEqual(inn1_final["score_overs"], "1.5")
        self.assertEqual(inn1_final["delivery_notation"], "1.5")

        # Verify cycle 1 and cycle 2 both returned in order
        self.assertEqual(balls[11]["match_cycle_id"], 1)
        self.assertEqual(balls[11]["innings"], 2)
        self.assertEqual(balls[12]["match_cycle_id"], 2)
        self.assertEqual(balls[12]["innings"], 1)

        # Replay since=10 returns seq 11, 12, 13
        s2, _, r2 = await call_asgi("GET", "/api/matches/demo/balls?since=10")
        self.assertEqual(s2, 200)
        self.assertEqual([b["seq"] for b in r2["balls"]], [11, 12, 13])

        # Empty replay when since >= latest_seq
        s3, _, r3 = await call_asgi("GET", "/api/matches/demo/balls?since=13")
        self.assertEqual(s3, 200)
        self.assertEqual(r3, {"balls": []})

    async def test_ball_replay_validation_and_404(self):
        neg_status, _, _ = await call_asgi("GET", "/api/matches/demo/balls?since=-1")
        self.assertEqual(neg_status, 422)

        str_status, _, _ = await call_asgi("GET", "/api/matches/demo/balls?since=abc")
        self.assertEqual(str_status, 422)

        missing_status, _, missing_data = await call_asgi("GET", "/api/matches/unknown/balls?since=0")
        self.assertEqual(missing_status, 404)
        self.assertEqual(missing_data["detail"], "Match not found")

    async def test_simulate_endpoint_auth_lease_preservation_and_errors(self):
        # 401 when unauthenticated
        unauth_status, _, _ = await call_asgi("POST", "/api/matches/demo/simulate")
        self.assertEqual(unauth_status, 401)

        # 403 when authenticated as fan
        fan_status, _, fan_data = await call_asgi(
            "POST",
            "/api/matches/demo/simulate",
            headers={"Authorization": f"Bearer {self.fan_token}"},
        )
        self.assertEqual(fan_status, 403)
        self.assertEqual(fan_data["detail"], "Administrator access required")

        # 404 for nonexistent match with admin token
        missing_status, _, _ = await call_asgi(
            "POST",
            "/api/matches/unknown/simulate",
            headers={"Authorization": f"Bearer {self.admin_token}"},
        )
        self.assertEqual(missing_status, 404)

        # Seed active automatic simulator lease on demo
        lease_expiry = datetime.now(timezone.utc) + timedelta(seconds=10)
        with self.SessionLocal() as db:
            demo = db.get(Match, "demo")
            demo.simulator_owner_id = "auto-worker-1"
            demo.simulator_lease_until = lease_expiry
            db.commit()

        # 200 for admin: simulates 1 delivery and preserves automatic worker's lease
        ok_status, _, ok_data = await call_asgi(
            "POST",
            "/api/matches/demo/simulate",
            headers={"Authorization": f"Bearer {self.admin_token}"},
        )
        self.assertEqual(ok_status, 200)
        self.assertEqual(ok_data["event"], "delivery")
        self.assertEqual(ok_data["ball"]["seq"], 1)
        self.assertEqual(ok_data["match"]["latest_seq"], 1)

        with self.SessionLocal() as db:
            demo_after = db.get(Match, "demo")
            self.assertEqual(demo_after.simulator_owner_id, "auto-worker-1")
            self.assertIsNotNone(demo_after.simulator_lease_until)

        # Database errors return sanitized 503 without exposing secrets
        with patch(
            "app.routers.matches.generate_next_delivery",
            side_effect=OperationalError("stmt", {}, Exception("postgresql://secret-leak")),
        ):
            err_status, _, err_data = await call_asgi(
                "POST",
                "/api/matches/demo/simulate",
                headers={"Authorization": f"Bearer {self.admin_token}"},
            )
            self.assertEqual(err_status, 503)
            self.assertNotIn("postgresql://", err_data["detail"])


if __name__ == "__main__":
    unittest.main()
