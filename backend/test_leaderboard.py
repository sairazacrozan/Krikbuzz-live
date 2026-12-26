import asyncio
import http.client
import json
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import uvicorn
import websockets

from app.core.security import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app, connection_manager, event_publisher
from app.models import Match, Prediction, PredictionBucket, PredictionStatus, User, UserRole
from app.realtime import ConnectionManager, InMemoryEventPublisher
from app.schemas.prediction import PredictionCreateRequest
from app.seed import seed_demo_match
from app.services.prediction_service import create_prediction
from app.simulation import DeliveryOutcome, DemoMatchSimulator, generate_next_delivery
from app.simulation.rules import start_new_match_cycle
from test_auth import call_asgi
from test_websocket import _find_free_port


def _create_isolated_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_fks(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    return engine


class LeaderboardApiTests(unittest.IsolatedAsyncioTestCase):
    """Isolated SQLite tests for leaderboard SQL aggregation, ranking, pagination, and cycles."""

    def setUp(self):
        self.engine = _create_isolated_engine()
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
            for idx, name in enumerate(
                ["Alice Fan", "Bob Fan", "Charlie Fan", "Dave Fan", "Eve Pending", "Frank Void"]
            ):
                u = User(
                    name=name,
                    email=f"lb_user_{idx}@secret-domain.test",
                    password_hash=hash_password("Pass@1234"),
                    role=UserRole.FAN,
                )
                db.add(u)
                self.users.append(u)
            db.commit()
            for u in self.users:
                db.refresh(u)

        self.tokens = [create_access_token(u.id) for u in self.users]

    def tearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _bowl_over(self, runs_per_ball: list[int], match_id: str = "demo") -> None:
        for r in runs_per_ball:
            with self.SessionLocal() as db:
                generate_next_delivery(db, match_id=match_id, outcome=DeliveryOutcome(runs_off_bat=r))

    async def test_empty_invalid_match_and_auth_checks(self):
        # Empty leaderboard initially
        st, _, data = await call_asgi("GET", "/api/matches/demo/leaderboard")
        self.assertEqual(st, 200)
        self.assertEqual(data["match_id"], "demo")
        self.assertEqual(data["match_cycle_id"], 1)
        self.assertEqual(data["entries"], [])
        self.assertEqual(data["total_participants"], 0)
        self.assertEqual(data["pagination"]["total_pages"], 0)

        # 404 for unknown match
        st404, _, _ = await call_asgi("GET", "/api/matches/unknown-match/leaderboard")
        self.assertEqual(st404, 404)
        st404_me, _, _ = await call_asgi(
            "GET",
            "/api/matches/unknown-match/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[0]}"},
        )
        self.assertEqual(st404_me, 404)

        # 401 for unauthenticated /leaderboard/me
        st401, _, _ = await call_asgi("GET", "/api/matches/demo/leaderboard/me")
        self.assertEqual(st401, 401)

    async def test_ranking_ties_accuracy_zero_points_pending_void_privacy_and_me(self):
        # Over 0 = 8 runs ("6-10"); Over 1 = 12 runs ("11+")
        # - Alice: Over 0 "6-10" (10) + Over 1 "6-10" (3) => 13 pts, 1 correct, 1 adj, 50.0% (+1 pending Over 2)
        # - Bob:   Over 0 "0-5" (3)  + Over 1 "11+" (10) => 13 pts, 1 correct, 1 adj, 50.0% (TIED #1 with Alice)
        # - Charlie: Over 0 "0-5" (3) + Over 1 "0-5" (0) => 3 pts, 0 correct, 1 adj, 1 inc, 0.0%
        # - Dave:  Over 1 "0-5" (0)  => 0 pts, 0 correct, 0 adj, 1 inc, 0.0% (zero-point participant included)
        # - Eve:   Pending only (Over 2 "11+") -> excluded from rankings, rank=None
        # - Frank: Void only (Over 3 "6-10" after innings ends) -> excluded from rankings, rank=None
        with self.SessionLocal() as db:
            # Over 0
            create_prediction(db, self.users[0].id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="6-10"))
            create_prediction(db, self.users[1].id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="0-5"))
            create_prediction(db, self.users[2].id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="0-5"))

            # Over 1
            create_prediction(db, self.users[0].id, "demo", PredictionCreateRequest(innings=1, over=1, bucket="6-10"))
            create_prediction(db, self.users[1].id, "demo", PredictionCreateRequest(innings=1, over=1, bucket="11+"))
            create_prediction(db, self.users[2].id, "demo", PredictionCreateRequest(innings=1, over=1, bucket="0-5"))
            create_prediction(db, self.users[3].id, "demo", PredictionCreateRequest(innings=1, over=1, bucket="0-5"))

            # Pending / future overs (Over 4 stays pending during Over 0-1, then voided after 10 wickets in Overs 2-3)
            create_prediction(db, self.users[0].id, "demo", PredictionCreateRequest(innings=1, over=4, bucket="6-10"))
            create_prediction(db, self.users[4].id, "demo", PredictionCreateRequest(innings=1, over=4, bucket="11+"))
            create_prediction(db, self.users[5].id, "demo", PredictionCreateRequest(innings=1, over=4, bucket="6-10"))

        self._bowl_over([1, 2, 1, 0, 2, 2])  # Over 0 = 8 runs ("6-10")
        self._bowl_over([4, 2, 0, 4, 2, 0])  # Over 1 = 12 runs ("11+")

        # Also add a void prediction on Frank directly on Over 0 via status void check: let's bowl 10 wickets in Over 2 to void Over 2 & Over 3? Wait: let's keep Eve pending first to check Eve's exclusion & /me!
        query_counts: list[int] = []

        @event.listens_for(self.engine, "before_cursor_execute")
        def count_sql(_conn, _cursor, _stmt, _params, _ctx, _many):
            query_counts.append(1)

        try:
            st, _, lb = await call_asgi("GET", "/api/matches/demo/leaderboard")
        finally:
            event.remove(self.engine, "before_cursor_execute", count_sql)

        self.assertEqual(st, 200)
        self.assertLessEqual(len(query_counts), 2)
        self.assertEqual(lb["total_participants"], 4)  # Eve (pending only) & Frank (pending only) excluded!
        entries = lb["entries"]
        self.assertEqual(len(entries), 4)

        # Verify tie-handling and stable user_id ordering:
        # Alice (id=users[0]) and Bob (id=users[1]) both have 13 pts, 1 correct -> both rank 1, ordered by user_id ASC
        # Charlie has 3 pts, 0 correct -> rank 3 (skips 2!)
        # Dave has 0 pts, 0 correct -> rank 4 (zero-point participant included!)
        self.assertEqual([e["user_id"] for e in entries], [self.users[i].id for i in range(4)])
        self.assertEqual([e["rank"] for e in entries], [1, 1, 3, 4])
        self.assertEqual([e["total_points"] for e in entries], [13, 13, 3, 0])
        self.assertEqual([e["accuracy"] for e in entries], [50.0, 50.0, 0.0, 0.0])
        self.assertEqual(entries[0]["correct_predictions"], 1)
        self.assertEqual(entries[0]["adjacent_predictions"], 1)
        self.assertEqual(entries[0]["incorrect_predictions"], 0)
        self.assertEqual(entries[3]["incorrect_predictions"], 1)

        # Privacy check: never expose email, password_hash, token, or private user fields
        serialized = json.dumps(lb)
        self.assertNotIn("secret-domain.test", serialized)
        self.assertNotIn("email", serialized)
        self.assertNotIn("password", serialized)

        # Test tie-breaking when total_points match (6 vs 6) but correct_predictions differ (0 vs ? -> e.g. 2x3=6 vs impossible in 1? No, 10+0=10 vs 3+3+3? Wait: let's test /me for Alice, Charlie, Dave, Eve!)
        _, _, me_alice = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[0]}"},
        )
        self.assertEqual(me_alice["rank"], 1)
        self.assertEqual(me_alice["total_points"], 13)
        self.assertEqual(me_alice["total_scored"], 2)
        self.assertEqual(me_alice["pending_predictions"], 1)
        self.assertEqual(me_alice["void_predictions"], 0)
        self.assertEqual(me_alice["accuracy"], 50.0)

        _, _, me_dave = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[3]}"},
        )
        self.assertEqual(me_dave["rank"], 4)
        self.assertEqual(me_dave["total_points"], 0)
        self.assertEqual(me_dave["incorrect_predictions"], 1)

        # Pending-only user gets rank=None and pending_predictions=1
        _, _, me_eve = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[4]}"},
        )
        self.assertIsNone(me_eve["rank"])
        self.assertEqual(me_eve["total_points"], 0)
        self.assertEqual(me_eve["total_scored"], 0)
        self.assertEqual(me_eve["pending_predictions"], 1)
        self.assertEqual(me_eve["accuracy"], 0.0)

        # End innings 1 via 10 wickets in Overs 2 & 3 -> Alice Over 2, Eve Over 2, Frank Over 3 all VOID!
        for _ in range(10):
            with self.SessionLocal() as db:
                generate_next_delivery(
                    db,
                    match_id="demo",
                    outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
                )

        _, _, lb_after_void = await call_asgi("GET", "/api/matches/demo/leaderboard")
        self.assertEqual(lb_after_void["total_participants"], 4)  # Frank (void only) still excluded!
        _, _, me_frank = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[5]}"},
        )
        self.assertIsNone(me_frank["rank"])
        self.assertEqual(me_frank["total_points"], 0)
        self.assertEqual(me_frank["total_scored"], 0)
        self.assertEqual(me_frank["void_predictions"], 1)
        self.assertEqual(me_frank["accuracy"], 0.0)
        _, _, me_alice_after = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[0]}"},
        )
        self.assertEqual(me_alice_after["pending_predictions"], 0)
        self.assertEqual(me_alice_after["void_predictions"], 1)
        self.assertEqual(me_alice_after["accuracy"], 50.0)  # Void prediction excluded from accuracy!

    async def test_correct_predictions_tiebreak_pagination_and_cycle_isolation(self):
        # Create two more users to test tiebreak: same total_points (13) vs (13)? Let's test 10 pts:
        # User A: 1 correct + 1 incorrect = 10 pts, 1 correct (ranks AHEAD of)
        # User B: 3 adjacent (3+3+3=9? No, 10 vs 3*3=9; wait: 13 pts (10+3+0=13, 1 correct) vs what? 10+3=13! Both 1 correct!)
        # Actually: User A: 30 pts (3x10 = 30, 3 correct) vs User B: 10+10+3+3+3 = 29? Wait: 10+3+3+3+3? No, 10+10+10=30 vs 10+10+3+3+3? Wait: 3*10 = 30 vs 10 + 10 + ... No: 3*10 = 30 (3 correct) vs 0 correct: 10*3 = 30 (ten adjacents = 30 pts, 0 correct)!
        # Even simpler: 30 pts = 1x10 + ...? Wait: gcd(10, 3) = 1 -> 3*10 = 30 (3 correct), 10*3 = 30 (0 correct) OR 1*10 + 1*3 = 13 vs 1*10 + 1*3 = 13.
        # In 2 overs, 10+0=10? Can't get 10 with adjacents (3,6,9,12). With 4 overs:
        # User A: 1 correct (10) + 1 adjacent (3)? No, in 10 overs User A gets 3*10 = 30 (3 correct), User B gets 10*3 = 30 (0 correct)!
        with self.SessionLocal() as db:
            # Bowl 10 overs of 0 runs (bucket "0-5")
            # User 0 predicts 3 overs as "0-5" (3x10 = 30 pts, 3 correct)
            # User 1 predicts 10 overs as "6-10" (10x3 = 30 pts, 0 correct)
            # User 2 predicts 1 over as "0-5" (10 pts), User 3 predicts 1 over as "6-10" (3 pts)
            for ov in range(3):
                create_prediction(db, self.users[0].id, "demo", PredictionCreateRequest(innings=1, over=ov, bucket="0-5"))
            for ov in range(10):
                create_prediction(db, self.users[1].id, "demo", PredictionCreateRequest(innings=1, over=ov, bucket="6-10"))
            create_prediction(db, self.users[2].id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="0-5"))
            create_prediction(db, self.users[3].id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="6-10"))

        for _ in range(10):
            self._bowl_over([0, 0, 0, 0, 0, 0])

        # Verify User 0 (30 pts, 3 correct) strictly beats User 1 (30 pts, 0 correct)!
        _, _, page1 = await call_asgi("GET", "/api/matches/demo/leaderboard?page=1&page_size=2")
        self.assertEqual(page1["total_participants"], 4)
        self.assertEqual(page1["pagination"], {
            "page": 1,
            "page_size": 2,
            "total_pages": 2,
            "has_next": True,
            "has_prev": False,
        })
        self.assertEqual([e["user_id"] for e in page1["entries"]], [self.users[0].id, self.users[1].id])
        self.assertEqual([e["rank"] for e in page1["entries"]], [1, 2])
        self.assertEqual(page1["entries"][0]["correct_predictions"], 3)
        self.assertEqual(page1["entries"][1]["correct_predictions"], 0)

        _, _, page2 = await call_asgi("GET", "/api/matches/demo/leaderboard?page=2&page_size=2")
        self.assertEqual([e["rank"] for e in page2["entries"]], [3, 4])
        self.assertEqual(page2["pagination"]["has_next"], False)
        self.assertEqual(page2["pagination"]["has_prev"], True)

        # Past-the-end page still returns total_participants=4 and empty entries
        _, _, page3 = await call_asgi("GET", "/api/matches/demo/leaderboard?page=3&page_size=2")
        self.assertEqual(page3["total_participants"], 4)
        self.assertEqual(page3["entries"], [])

        # page_size > 100 rejected with 422
        st_422, _, _ = await call_asgi("GET", "/api/matches/demo/leaderboard?page_size=101")
        self.assertEqual(st_422, 422)

        # Transition match to Cycle 2 -> default leaderboard starts empty; Cycle 1 preserved!
        with self.SessionLocal() as db:
            match = db.get(Match, "demo")
            start_new_match_cycle(match)
            db.commit()

        _, _, c2_default = await call_asgi("GET", "/api/matches/demo/leaderboard")
        self.assertEqual(c2_default["match_cycle_id"], 2)
        self.assertEqual(c2_default["total_participants"], 0)
        self.assertEqual(c2_default["entries"], [])

        _, _, c2_me = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me",
            headers={"Authorization": f"Bearer {self.tokens[0]}"},
        )
        self.assertEqual(c2_me["match_cycle_id"], 2)
        self.assertIsNone(c2_me["rank"])
        self.assertEqual(c2_me["total_points"], 0)

        # Historical Cycle 1 leaderboard & /me remain intact
        _, _, c1_hist = await call_asgi("GET", "/api/matches/demo/leaderboard?match_cycle_id=1")
        self.assertEqual(c1_hist["match_cycle_id"], 1)
        self.assertEqual(c1_hist["total_participants"], 4)
        _, _, c1_me = await call_asgi(
            "GET",
            "/api/matches/demo/leaderboard/me?match_cycle_id=1",
            headers={"Authorization": f"Bearer {self.tokens[0]}"},
        )
        self.assertEqual(c1_me["total_points"], 30)
        self.assertEqual(c1_me["rank"], 1)


class LiveLeaderboardWebSocketTests(unittest.IsolatedAsyncioTestCase):
    """Real WebSocket server tests for leaderboard_update events and ball sequence integrity."""

    async def asyncSetUp(self):
        self.engine = _create_isolated_engine()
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
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()
        self.redis_patch = patch("app.main.settings.REDIS_ENABLED", False)
        self.redis_patch.start()
        self.sim_patch = patch("app.main.settings.SIMULATOR_ENABLED", False)
        self.sim_patch.start()

        with self.SessionLocal() as db:
            seed_demo_match(db)
            fan = User(
                name="WS Fan",
                email="ws_fan@example.com",
                password_hash=hash_password("FanPass@123"),
                role=UserRole.FAN,
            )
            admin = User(
                name="WS Admin",
                email="ws_admin@example.com",
                password_hash=hash_password("AdminPass@123"),
                role=UserRole.ADMIN,
            )
            db.add_all([fan, admin])
            db.commit()
            db.refresh(fan)
            db.refresh(admin)
            self.fan_id = fan.id
            self.admin_token = create_access_token(admin.id)

        self.port = _find_free_port()
        self.ws_base = f"ws://127.0.0.1:{self.port}/ws"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.server_task = asyncio.create_task(self.server.serve())
        for _ in range(50):
            if self.server.started:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(self.server.started)

    async def asyncTearDown(self):
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.server_task, timeout=5.0)
        except TimeoutError:
            self.server_task.cancel()
        self.sim_patch.stop()
        self.redis_patch.stop()
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _http_get(self, path: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def _http_simulate(self) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "POST",
                "/api/matches/demo/simulate",
                headers={"Authorization": f"Bearer {self.admin_token}"},
            )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    async def test_auto_admin_cycle_notifications_rollback_and_reconnect(self):
        # Submit prediction on Over 0
        with self.SessionLocal() as db:
            create_prediction(db, self.fan_id, "demo", PredictionCreateRequest(innings=1, over=0, bucket="0-5"))

        # Connect WebSocket client before any deliveries
        async with websockets.connect(f"{self.ws_base}?matchId=demo&since=0") as ws:
            # Bowl 5 automatic deliveries via DemoMatchSimulator -> NO leaderboard_update on mid-over balls!
            sim = DemoMatchSimulator(
                session_factory=self.SessionLocal,
                engine=self.engine,
                match_id="demo",
                interval_seconds=0.05,
                publisher=app.state.publisher,
            )
            from app.realtime.publisher import publish_delivery_result

            pre_count = 0
            while True:
                res = await asyncio.to_thread(sim.run_once_sync)
                await publish_delivery_result(app.state.publisher, res)
                pre_count += 1
                if res.match.legal_balls >= 5:
                    break

            received_pre = [json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0)) for _ in range(pre_count)]
            self.assertTrue(all(m["type"] == "ball" for m in received_pre))
            self.assertEqual([m["seq"] for m in received_pre], list(range(1, pre_count + 1)))

            # Confirm no extra notification sitting on the socket
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), timeout=0.15)

            # Verify rollback of next ball emits neither ball nor leaderboard_update
            with self.SessionLocal() as bad_db:
                with patch("app.simulation.service.score_predictions_for_delivery", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        generate_next_delivery(bad_db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=0))
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), timeout=0.15)

            # Complete Over 0 via admin POST /api/matches/demo/simulate -> receives ball + leaderboard_update!
            over_end_seq = pre_count
            while True:
                sim_status, sim_body = await asyncio.to_thread(self._http_simulate)
                self.assertEqual(sim_status, 200)
                over_end_seq = sim_body["ball"]["seq"]
                if sim_body["match"]["legal_balls"] >= 6 or sim_body["match"]["current_innings"] > 1:
                    break

            over_msgs = []
            while True:
                try:
                    over_msgs.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=0.4)))
                except TimeoutError:
                    break
            lb_msgs = [m for m in over_msgs if m.get("type") == "leaderboard_update"]
            self.assertEqual(len(lb_msgs), 1)
            self.assertEqual(lb_msgs[0], {
                "type": "leaderboard_update",
                "match_id": "demo",
                "match_cycle_id": 1,
                "innings": 1,
                "over_number": 0,
                "delivery_seq": over_end_seq,
                "predictions_scored": 1,
                "predictions_voided": 0,
                "reason": "over_scored",
            })

            # Mark match COMPLETED, simulate next ball (starts Cycle 2) -> emits ball + new_match_cycle notification!
            with self.SessionLocal() as db:
                m = db.get(Match, "demo")
                from app.models import MatchStatus
                m.status = MatchStatus.COMPLETED
                db.commit()

            st_c2, c2_body = await asyncio.to_thread(self._http_simulate)
            self.assertEqual(st_c2, 200)
            c2_start_seq = over_end_seq + 1
            self.assertEqual(c2_body["ball"]["seq"], c2_start_seq)
            msg_ball_c2 = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            msg_cycle = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            self.assertEqual(msg_ball_c2["seq"], c2_start_seq)
            self.assertEqual(msg_ball_c2["match_cycle_id"], 2)
            self.assertEqual(msg_cycle["type"], "leaderboard_update")
            self.assertEqual(msg_cycle["match_cycle_id"], 2)
            self.assertEqual(msg_cycle["delivery_seq"], c2_start_seq)
            self.assertEqual(msg_cycle["reason"], "new_match_cycle")

        # Predict Cycle 2 Over 1 (allowed after Cycle 2 ball 1 started Over 0) while disconnected
        with self.SessionLocal() as db:
            create_prediction(db, self.fan_id, "demo", PredictionCreateRequest(innings=1, over=1, bucket="11+"))
        # Finish Over 0 and Over 1 in Cycle 2 while client is disconnected (handles any random extras)
        last_seq = c2_start_seq
        for _ in range(30):
            st_off, sim_body = await asyncio.to_thread(self._http_simulate)
            self.assertEqual(st_off, 200)
            last_seq = sim_body["ball"]["seq"]
            if sim_body["match"]["legal_balls"] >= 12 or sim_body["match"]["current_innings"] > 1:
                break

        # Client reconnects with since=over_end_seq: replay sends ONLY balls [c2_start_seq..last_seq], NO leaderboard_update in replay!
        expected_count = last_seq - over_end_seq
        async with websockets.connect(f"{self.ws_base}?matchId=demo&since={over_end_seq}") as ws_reconnected:
            replayed = [
                json.loads(await asyncio.wait_for(ws_reconnected.recv(), timeout=2.0))
                for _ in range(expected_count)
            ]
            self.assertEqual([m["type"] for m in replayed], ["ball"] * expected_count)
            self.assertEqual([m["seq"] for m in replayed], list(range(c2_start_seq, last_seq + 1)))

        lb_status, lb_cycle2 = await asyncio.to_thread(self._http_get, "/api/matches/demo/leaderboard")
        self.assertEqual(lb_status, 200)
        self.assertEqual(lb_cycle2["match_cycle_id"], 2)
        self.assertEqual(lb_cycle2["total_participants"], 1)


if __name__ == "__main__":
    unittest.main()
