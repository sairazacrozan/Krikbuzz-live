"""Bounded End-to-End Integration Verification for Phase 5.4 (HTTP + Dual WebSockets).

Verifies two fans, duplicate rejection, first-ball over lock, over completion scoring,
dual WebSocket leaderboard_update notifications, personal stats, reconnect REST recovery,
and match cycle reset using an isolated in-memory database and live Uvicorn server.
"""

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
from app.main import app, event_publisher
from app.models import Match, MatchStatus, User, UserRole
from app.seed import seed_demo_match
from test_websocket import _find_free_port


class Phase54E2EIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_fks(dbapi_connection, _record):
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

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
            fan1 = User(
                name="E2E Fan One",
                email="e2e_fan1@example.com",
                password_hash=hash_password("FanPass@123"),
                role=UserRole.FAN,
            )
            fan2 = User(
                name="E2E Fan Two",
                email="e2e_fan2@example.com",
                password_hash=hash_password("FanPass@123"),
                role=UserRole.FAN,
            )
            admin = User(
                name="E2E Admin",
                email="e2e_admin@example.com",
                password_hash=hash_password("AdminPass@123"),
                role=UserRole.ADMIN,
            )
            db.add_all([fan1, fan2, admin])
            db.commit()
            for u in (fan1, fan2, admin):
                db.refresh(u)
            self.fan1_id, self.fan2_id = fan1.id, fan2.id
            self.fan1_token = create_access_token(fan1.id)
            self.fan2_token = create_access_token(fan2.id)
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

    def _http(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {}
            payload = None
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body)
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    async def test_full_two_fan_prediction_scoring_reconnect_and_cycle_reset_e2e(self):
        # 1. Both fans connect simultaneously to WebSocket
        async with (
            websockets.connect(f"{self.ws_base}?matchId=demo&since=0") as ws1,
            websockets.connect(f"{self.ws_base}?matchId=demo&since=0") as ws2,
        ):
            # 2. Fan 1 submits "0-5" for Over 0; Fan 2 submits "6-10" for Over 1 and tries Over 0
            st1, p1 = await asyncio.to_thread(
                self._http, "POST", "/api/matches/demo/predictions",
                {"innings": 1, "over": 0, "bucket": "0-5"}, self.fan1_token,
            )
            self.assertEqual(st1, 201)
            self.assertEqual(p1["status"], "pending")

            # Duplicate rejection for Fan 1
            st_dup, _ = await asyncio.to_thread(
                self._http, "POST", "/api/matches/demo/predictions",
                {"innings": 1, "over": 0, "bucket": "6-10"}, self.fan1_token,
            )
            self.assertEqual(st_dup, 409)

            # 3. Simulate first delivery -> Over 0 closes immediately for Fan 2
            st_sim1, _ = await asyncio.to_thread(
                self._http, "POST", "/api/matches/demo/simulate", None, self.admin_token
            )
            self.assertEqual(st_sim1, 200)
            st_late, _ = await asyncio.to_thread(
                self._http, "POST", "/api/matches/demo/predictions",
                {"innings": 1, "over": 0, "bucket": "6-10"}, self.fan2_token,
            )
            self.assertEqual(st_late, 409)

            # Verify Fan 2 can still predict Over 1 before it starts
            st2, _ = await asyncio.to_thread(
                self._http, "POST", "/api/matches/demo/predictions",
                {"innings": 1, "over": 1, "bucket": "6-10"}, self.fan2_token,
            )
            self.assertEqual(st2, 201)

            # 4. Complete Over 0 via admin simulate calls (handles random extras gracefully)
            while True:
                st_s, res_s = await asyncio.to_thread(
                    self._http, "POST", "/api/matches/demo/simulate", None, self.admin_token
                )
                self.assertEqual(st_s, 200)
                if res_s["match"]["legal_balls"] >= 6 or res_s["match"]["current_innings"] > 1:
                    break

            # 5. Drain both WebSocket streams and verify BOTH receive identical leaderboard_update
            ws1_events, ws2_events = [], []
            for ws, collector in ((ws1, ws1_events), (ws2, ws2_events)):
                while True:
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.4))
                        collector.append(msg)
                    except TimeoutError:
                        break

            lb_evts_1 = [e for e in ws1_events if e.get("type") == "leaderboard_update"]
            lb_evts_2 = [e for e in ws2_events if e.get("type") == "leaderboard_update"]
            self.assertEqual(len(lb_evts_1), 1)
            self.assertEqual(lb_evts_1, lb_evts_2)
            self.assertEqual(lb_evts_1[0]["reason"], "over_scored")
            self.assertEqual(lb_evts_1[0]["predictions_scored"], 1)

        # 6. Verify scored points, personal stats, and single occurrence in history
        _, hist1 = await asyncio.to_thread(self._http, "GET", "/api/matches/demo/predictions", None, self.fan1_token)
        self.assertEqual(len(hist1["predictions"]), 1)
        self.assertEqual(hist1["predictions"][0]["status"], "scored")

        _, me1 = await asyncio.to_thread(self._http, "GET", "/api/matches/demo/leaderboard/me", None, self.fan1_token)
        self.assertEqual(me1["rank"], 1)
        self.assertEqual(me1["total_scored"], 1)

        # 7. Simulate cycle transition while disconnected, then verify Cycle 2 reset & Cycle 1 history
        with self.SessionLocal() as db:
            m = db.get(Match, "demo")
            m.status = MatchStatus.COMPLETED
            db.commit()
        _, res_c2 = await asyncio.to_thread(
            self._http, "POST", "/api/matches/demo/simulate", None, self.admin_token
        )
        self.assertEqual(res_c2["match"]["match_cycle_id"], 2)

        _, lb_c2 = await asyncio.to_thread(self._http, "GET", "/api/matches/demo/leaderboard")
        self.assertEqual(lb_c2["match_cycle_id"], 2)
        self.assertEqual(lb_c2["total_participants"], 0)

        _, lb_c1 = await asyncio.to_thread(self._http, "GET", "/api/matches/demo/leaderboard?match_cycle_id=1")
        self.assertEqual(lb_c1["match_cycle_id"], 1)
        self.assertEqual(lb_c1["total_participants"], 1)


if __name__ == "__main__":
    unittest.main()
