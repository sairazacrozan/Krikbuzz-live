import asyncio
import json
import time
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
from app.models import Ball, Match, User, UserRole
from app.routers.ai import get_ai_gemini_client, get_ask_rate_limiter
from app.seed import seed_demo_match
from app.services.ai_cricket_service import (
    answer_match_question,
    build_grounded_match_context,
    generate_ball_commentary,
    generate_factual_ball_commentary,
    snapshot_ball_for_commentary,
)
from app.services.commentary_worker import AICommentaryCoordinator
from app.services.gemini_client import (
    DEFAULT_GEMINI_MODEL,
    GeminiClient,
    GeminiSafetyBlockedError,
    GeminiUnavailableError,
    SharedGeminiQuotaCoordinator,
    resolve_gemini_model,
)
from app.services.rate_limiter import RollingWindowRateLimiter
from app.simulation import DeliveryOutcome, generate_next_delivery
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
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    return engine


class Phase7QuotaAndFallbackUnitTests(unittest.TestCase):
    def test_retired_models_never_selected_and_quota_priority_prefers_interactive(self):
        self.assertEqual(resolve_gemini_model(""), DEFAULT_GEMINI_MODEL)
        self.assertEqual(resolve_gemini_model("gemini-2.5-flash"), "gemini-3.5-flash-lite")
        self.assertEqual(resolve_gemini_model("gemini-2.5-flash-lite"), "gemini-3.5-flash-lite")
        self.assertEqual(resolve_gemini_model("gemini-3.5-flash-lite"), "gemini-3.5-flash-lite")

        quota = SharedGeminiQuotaCoordinator(
            max_concurrent=2,
            background_rpm_limit=1,
            cooldown_seconds=5.0,
        )
        # Background works once within RPM budget
        self.assertTrue(quota.try_enter(high_priority=False))
        quota.exit(high_priority=False)
        # Second background call yields immediately because RPM budget (1) reached
        self.assertFalse(quota.try_enter(high_priority=False))
        # High priority still proceeds!
        self.assertTrue(quota.try_enter(high_priority=True))
        quota.exit(high_priority=True, rate_limited=True, daily_quota_exhausted=True)
        # Cooldown blocks background calls cleanly and uses longer daily cooldown when RPD hit
        self.assertTrue(quota.in_cooldown())
        self.assertFalse(quota.try_enter(high_priority=False))
        self.assertGreater(quota.snapshot()["cooldown_remaining_s"], 20.0)

    def test_production_config_warnings_and_daily_commentary_toggle(self):
        from app.config import Settings

        weak_cfg = Settings(
            DATABASE_URL="sqlite:///./x.db",
            JWT_SECRET_KEY="short",
            FRONTEND_URL="http://localhost:5173",
            DEBUG=False,
        )
        warns = weak_cfg.check_production_warnings()
        self.assertEqual(len(warns), 2)

        strong_cfg = Settings(
            DATABASE_URL="postgresql+psycopg://u:p@h/db",
            JWT_SECRET_KEY="a-very-long-production-jwt-secret-key-over-32-chars",
            FRONTEND_URL="https://krikbuzz-live.vercel.app",
            DEBUG=False,
            AI_BALL_COMMENTARY_ENABLED=False,
        )
        self.assertEqual(strong_cfg.check_production_warnings(), [])
        self.assertFalse(strong_cfg.AI_BALL_COMMENTARY_ENABLED)

    def test_commentary_falls_back_factually_on_quota_or_unavailable(self):
        quota = SharedGeminiQuotaCoordinator(max_concurrent=1, background_rpm_limit=1, cooldown_seconds=10.0)
        client = GeminiClient(api_key="dummy", quota_coordinator=quota)
        snap = {
            "match_id": "demo",
            "seq": 1,
            "batter": "Aarav Mehta",
            "bowler": "Vikram Nair",
            "runs_off_bat": 4,
            "extra_runs": 0,
            "extra_type": None,
            "total_runs": 4,
            "is_wicket": False,
            "wicket_type": None,
            "dismissed_player": None,
            "is_legal_delivery": True,
            "score_runs": 4,
            "score_wickets": 0,
            "score_overs": "0.1",
            "delivery_notation": "0.1",
        }
        with patch.object(client, "generate_json", side_effect=GeminiUnavailableError("quota", is_rate_limited=True)):
            text, source = generate_ball_commentary(snap, client)
            self.assertEqual(source, "fallback")
            self.assertEqual(text, generate_factual_ball_commentary(snap))
            self.assertIn("FOUR", text)


class Phase7AiApiAndCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = _create_isolated_engine()
        self.SessionLocal = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        self.quota = SharedGeminiQuotaCoordinator(max_concurrent=4, background_rpm_limit=20)
        self.mock_client = GeminiClient(api_key="dummy-key", quota_coordinator=self.quota)
        self.ask_limiter = RollingWindowRateLimiter(max_attempts=10, window_seconds=30.0)

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_ai_gemini_client] = lambda: self.mock_client
        app.dependency_overrides[get_ask_rate_limiter] = lambda: self.ask_limiter

        with self.SessionLocal() as db:
            seed_demo_match(db)
            fan = User(
                name="AskFan",
                email="askfan@example.com",
                password_hash=hash_password("Pass@1234"),
                role=UserRole.FAN,
            )
            db.add(fan)
            db.commit()
            db.refresh(fan)
            self.fan_token = create_access_token(fan.id)

            # Seed 2 deliveries so grounded stats exist
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"))

    async def asyncTearDown(self):
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    async def test_ask_the_match_and_summary_grounding_auth_and_safety(self):
        # 401 unauthenticated
        st_unauth, _, _ = await call_asgi("POST", "/api/matches/demo/ask", body={"question": "Who scored runs?"})
        self.assertEqual(st_unauth, 401)

        # 422 too short / too long
        st_short, _, _ = await call_asgi(
            "POST",
            "/api/matches/demo/ask",
            body={"question": "hi"},
            headers={"Authorization": f"Bearer {self.fan_token}"},
        )
        self.assertEqual(st_short, 422)

        # 404 unknown match
        st_404, _, _ = await call_asgi(
            "POST",
            "/api/matches/unknown/ask",
            body={"question": "Who is winning?"},
            headers={"Authorization": f"Bearer {self.fan_token}"},
        )
        self.assertEqual(st_404, 404)

        # Valid grounded answer
        class FakeRes:
            data = {
                "answer": "Krikbuzz Strikers are 4/1 in 0.2 overs.",
                "grounded_facts": ["Score: 4/1 (0.2 ov)", "Wicket: bowled"],
            }
            model = "gemini-3.5-flash-lite"

        with patch.object(self.mock_client, "generate_json", return_value=FakeRes()):
            st_ok, _, body_ok = await call_asgi(
                "POST",
                "/api/matches/demo/ask",
                body={"question": "What is the current score and wickets?"},
                headers={"Authorization": f"Bearer {self.fan_token}"},
            )
        self.assertEqual(st_ok, 200)
        self.assertEqual(body_ok["model"], "gemini-3.5-flash-lite")
        self.assertEqual(body_ok["verification_status"], "verified_ai")
        self.assertIn("4/1", body_ok["answer"])
        self.assertEqual(len(body_ok["grounded_facts"]), 2)

        # Fabricated score claim -> caught by validator and replaced with verified deterministic stats
        class FabricatedScoreRes:
            data = {"answer": "They are cruising at 245/3 right now!", "grounded_facts": []}
            model = "gemini-3.5-flash-lite"

        with patch.object(self.mock_client, "generate_json", return_value=FabricatedScoreRes()):
            st_fab, _, body_fab = await call_asgi(
                "POST",
                "/api/matches/demo/ask",
                body={"question": "How many runs have they scored?"},
                headers={"Authorization": f"Bearer {self.fan_token}"},
            )
        self.assertEqual(st_fab, 200)
        self.assertEqual(body_fab["verification_status"], "deterministic_fallback")
        self.assertIn("4/1", body_fab["answer"])
        self.assertNotIn("245/3", body_fab["answer"])

        # Incorrect run rate claim -> caught by validator and replaced deterministically
        class BadRateRes:
            data = {"answer": "The current run rate is 31.50 runs per over.", "grounded_facts": []}
            model = "gemini-3.5-flash-lite"

        with patch.object(self.mock_client, "generate_json", return_value=BadRateRes()):
            st_rate, _, body_rate = await call_asgi(
                "POST",
                "/api/matches/demo/ask",
                body={"question": "What is the current run rate?"},
                headers={"Authorization": f"Bearer {self.fan_token}"},
            )
        self.assertEqual(st_rate, 200)
        self.assertEqual(body_rate["verification_status"], "deterministic_fallback")
        self.assertIn("12.00", body_rate["answer"])

        # Unsupported off-topic question -> handled cleanly without calling Gemini or fabricating
        st_unsup, _, body_unsup = await call_asgi(
            "POST",
            "/api/matches/demo/ask",
            body={"question": "What is the stadium weather and player age?"},
            headers={"Authorization": f"Bearer {self.fan_token}"},
        )
        self.assertEqual(st_unsup, 200)
        self.assertEqual(body_unsup["verification_status"], "deterministic_fallback")
        self.assertIn("4/1", body_unsup["answer"])

        # Previous-cycle isolation: transitioning to Cycle 2 resets active context strictly to Cycle 2
        from app.simulation.rules import start_new_match_cycle
        with self.SessionLocal() as db:
            m = db.get(Match, "demo")
            start_new_match_cycle(m)
            db.commit()
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))
            ctx_c2 = build_grounded_match_context(db, match_id="demo")
        self.assertEqual(ctx_c2["match_cycle_id"], 2)
        self.assertEqual(ctx_c2["runs"], 1)
        self.assertEqual(ctx_c2["wickets"], 0)
        self.assertEqual(ctx_c2["total_deliveries_in_scope"], 1)

        # Persistent innings summary survives after memory cache clear
        st_hist_sum, _, hist_sum = await call_asgi("GET", "/api/matches/demo/summary?match_cycle_id=1&innings=1")
        self.assertEqual(st_hist_sum, 200)
        # Subsequent call with Gemini failing still loads persisted summary from DB!
        with patch.object(self.mock_client, "generate_json", side_effect=GeminiUnavailableError("down")):
            st_reloaded, _, reloaded_sum = await call_asgi("GET", "/api/matches/demo/summary?match_cycle_id=1&innings=1")
        self.assertEqual(st_reloaded, 200)
        self.assertEqual(reloaded_sum["summary"], hist_sum["summary"])

        # Safety blocked -> 422
        with patch.object(self.mock_client, "generate_json", side_effect=GeminiSafetyBlockedError("Blocked")):
            st_safety, _, _ = await call_asgi(
                "POST",
                "/api/matches/demo/ask",
                body={"question": "Offensive harmful prompt"},
                headers={"Authorization": f"Bearer {self.fan_token}"},
            )
        self.assertEqual(st_safety, 422)

        # Summary endpoint returns fallback cleanly when live cycle AI fails
        with patch.object(self.mock_client, "generate_json", side_effect=GeminiUnavailableError("busy")):
            st_sum, _, sum_body = await call_asgi("GET", "/api/matches/demo/summary")
        self.assertEqual(st_sum, 200)
        self.assertEqual(sum_body["source"], "fallback")
        self.assertEqual(sum_body["stats_snapshot"]["runs"], 1)
        self.assertEqual(sum_body["stats_snapshot"]["wickets"], 0)

    async def test_async_commentary_coordinator_never_blocks_and_broadcasts_over_ws(self):
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()
        self.sim_patch = patch("app.main.settings.SIMULATOR_ENABLED", False)
        self.sim_patch.start()

        class SlowFakeResult:
            data = {"commentary": "Crisp cover drive racing past point for four!"}
            model = "gemini-3.5-flash-lite"

        def slow_generate_json(**_kwargs):
            time.sleep(0.15)
            return SlowFakeResult()

        coordinator = AICommentaryCoordinator(
            publisher=app.state.publisher,
            session_factory=self.SessionLocal,
            client_factory=lambda: self.mock_client,
            max_queue_size=4,
        )
        await coordinator.start()

        port = _find_free_port()
        redis_patch = patch("app.main.settings.REDIS_ENABLED", False)
        ai_ball_patch = patch("app.services.commentary_worker.settings.AI_BALL_COMMENTARY_ENABLED", True)
        ai_mode_patch = patch("app.services.commentary_worker.settings.COMMENTARY_MODE", "all")
        redis_patch.start()
        ai_ball_patch.start()
        ai_mode_patch.start()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        server_task = asyncio.create_task(server.serve())
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)

        try:
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since=2") as ws:
                with patch.object(self.mock_client, "generate_json", side_effect=slow_generate_json):
                    with self.SessionLocal() as db:
                        res = generate_next_delivery(
                            db,
                            match_id="demo",
                            outcome=DeliveryOutcome(runs_off_bat=4),
                        )

                    t0 = time.perf_counter()
                    queued = coordinator.enqueue_delivery(res)
                    enqueue_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertTrue(queued)
                    self.assertLess(enqueue_ms, 25.0)

                    ws_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.5))
                    self.assertEqual(ws_msg["type"], "commentary_update")
                    self.assertEqual(ws_msg["seq"], 3)
                    self.assertEqual(ws_msg["source"], "ai")
                    self.assertIn("Crisp cover drive", ws_msg["commentary"])

                with self.SessionLocal() as verify_db:
                    b3 = verify_db.query(Ball).filter(Ball.match_id == "demo", Ball.seq == 3).one()
                    self.assertEqual(b3.commentary, "Crisp cover drive racing past point for four!")
                    self.assertEqual(b3.commentary_source, "ai")

                # Stale delayed commentary cannot overwrite already-settled 'ai' ball
                overwritten = coordinator._persist_ball_commentary_sync(
                    "demo", 3, "Late stale fallback", "fallback"
                )
                self.assertFalse(overwritten)

                # Replay REST API preserves commentary_source='ai' after reconnect/reload
                st_replay, _, replay_body = await call_asgi("GET", "/api/matches/demo/balls?since=0")
                self.assertEqual(st_replay, 200)
                ball_3_api = next(b for b in replay_body["balls"] if b["seq"] == 3)
                self.assertEqual(ball_3_api["commentary_source"], "ai")

                # Recovery finalizes any pending deliveries left from a simulated crash
                with self.SessionLocal() as db:
                    res4 = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=2))
                    self.assertEqual(res4.ball.commentary_source, "pending")
                    self.assertIsNotNone(res4.ball.commentary)
                recovered_count = coordinator.recover_unfinished_commentary_sync()
                self.assertGreaterEqual(recovered_count, 1)
                with self.SessionLocal() as db:
                    b4 = db.query(Ball).filter(Ball.match_id == "demo", Ball.seq == 4).one()
                    self.assertEqual(b4.commentary_source, "fallback")
        finally:
            await coordinator.stop()
            server.should_exit = True
            try:
                await asyncio.wait_for(server_task, timeout=5.0)
            except TimeoutError:
                server_task.cancel()
            self.sim_patch.stop()
            ai_mode_patch.stop()
            ai_ball_patch.stop()
            redis_patch.stop()
            event_publisher._last_published_seq.clear()
            event_publisher._pending.clear()


if __name__ == "__main__":
    unittest.main()
