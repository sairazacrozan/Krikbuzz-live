"""Phase 10.4 tests: WebSocket burst contention, pool isolation, simulator continuity, and AI provider options."""

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool, StaticPool
import uvicorn
import websockets

from app.config import Settings
from app.database import Base, get_db
from app.main import app, event_publisher
from app.models import Ball, Match, MatchStatus
from app.realtime import ConnectionManager
from app.realtime.publisher import InMemoryEventPublisher, publish_delivery_result
from app.routers.ws import _load_match_and_replay_sync
from app.seed import seed_demo_match
from app.services.ai_cricket_service import (
    compact_ball_facts_for_prompt,
    generate_ball_commentary,
    generate_factual_ball_commentary,
    snapshot_ball_for_commentary,
)
from app.services.gemini_client import (
    GeminiClient,
    GeminiJsonResult,
    OpenAICompatibleJsonClient,
    build_commentary_client,
)
from app.simulation import DeliveryOutcome, generate_next_delivery
from app.simulation.worker import DemoMatchSimulator
from test_websocket import _find_free_port


class Phase104WebSocketAndPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_query_fast_path_and_unknown_match_rejection(self):
        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

        with SL() as db:
            seed_demo_match(db)
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))

        def override_db():
            db = SL()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        try:
            sql_statements: list[str] = []

            @event.listens_for(eng, "before_cursor_execute")
            def count_sql(_conn, _cursor, statement, _params, _ctx, _many):
                sql_statements.append(statement)

            # Caught-up client (since == latest_seq == 1) executes ONLY 1 SELECT on matches (skips balls table!)
            exists, chunk = _load_match_and_replay_sync(app, "demo", since=1, statement_timeout_ms=5000, limit=200)
            self.assertTrue(exists)
            self.assertEqual(chunk, [])
            self.assertEqual(len(sql_statements), 1)
            self.assertIn("matches", sql_statements[0].lower())

            # Unknown match over real WebSocket returns error frame and closes with 1008
            event_publisher._last_published_seq.clear()
            event_publisher._pending.clear()
            port = _find_free_port()
            with patch("app.main.settings.REDIS_ENABLED", False), patch("app.main.settings.SIMULATOR_ENABLED", False):
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
                srv_task = asyncio.create_task(server.serve())
                while not server.started:
                    await asyncio.sleep(0.05)
                try:
                    async with websockets.connect(f"ws://127.0.0.1:{port}/ws?matchId=missing_id&since=0") as ws:
                        err_frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                        self.assertEqual(err_frame["type"], "error")
                        self.assertIn("Match not found", err_frame["detail"])
                        try:
                            await asyncio.wait_for(ws.recv(), timeout=3.0)
                        except websockets.exceptions.ConnectionClosed as closed:
                            self.assertEqual(closed.code, 1008)
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(srv_task, timeout=5.0)
        finally:
            app.dependency_overrides.clear()
            eng.dispose()

    async def test_50_client_burst_concurrency_capped_and_simulator_unstarved(self):
        tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db_path = tf.name
        tf.close()
        eng = create_engine(
            f"sqlite:///{db_path}",
            connect_args={"check_same_thread": False, "timeout": 15},
            poolclass=QueuePool,
            pool_size=4,
            max_overflow=2,
            pool_timeout=5.0,
        )

        @event.listens_for(eng, "connect")
        def wal_pragma(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

        with SL() as db:
            seed_demo_match(db)
            for _ in range(10):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))

        def override_db():
            db = SL()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()
        port = _find_free_port()

        try:
            with (
                patch("app.main.SessionLocal", SL),
                patch("app.main.engine", eng),
                patch("app.main.settings.REDIS_ENABLED", False),
                patch("app.main.settings.SIMULATOR_ENABLED", True),
                patch("app.main.settings.SIMULATOR_INTERVAL_SECONDS", 0.25),
                patch("app.main.settings.WS_REPLAY_DB_CONCURRENCY", 3),
            ):
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
                srv_task = asyncio.create_task(server.serve())
                while not server.started:
                    await asyncio.sleep(0.05)

                try:
                    # Connect 50 simultaneous WebSocket clients while balls 1..10 replay and live balls >10 stream!
                    received_by_client: list[list[int]] = [[] for _ in range(50)]

                    async def run_client(idx: int):
                        async with websockets.connect(
                            f"ws://127.0.0.1:{port}/ws?matchId=demo&since=5",
                            open_timeout=10.0,
                        ) as ws:
                            deadline = time.monotonic() + 8.0
                            while time.monotonic() < deadline and len(received_by_client[idx]) < 10:
                                raw = await asyncio.wait_for(ws.recv(), timeout=4.0)
                                ev = json.loads(raw)
                                if ev.get("type") == "ball":
                                    received_by_client[idx].append(int(ev["seq"]))

                    await asyncio.gather(*(run_client(i) for i in range(50)))

                    for idx, seqs in enumerate(received_by_client):
                        self.assertEqual(seqs, sorted(seqs), f"Client {idx} out of order: {seqs}")
                        self.assertEqual(len(seqs), len(set(seqs)), f"Client {idx} had duplicates: {seqs}")
                        self.assertEqual(seqs[:5], [6, 7, 8, 9, 10], f"Client {idx} missed replay: {seqs}")
                        self.assertEqual(seqs, list(range(6, seqs[-1] + 1)), f"Client {idx} has sequence gap: {seqs}")

                    self.assertGreaterEqual(app.state.simulator.ticks_completed, 5)
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(srv_task, timeout=6.0)
        finally:
            app.dependency_overrides.clear()
            eng.dispose()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(db_path + suffix)
                except OSError:
                    pass

    async def test_dedicated_simulator_executor_survives_default_threadpool_saturation(self):
        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
        with SL() as db:
            seed_demo_match(db)

        mgr = ConnectionManager()
        pub = InMemoryEventPublisher(mgr)
        sim = DemoMatchSimulator(
            session_factory=SL,
            engine=eng,
            match_id="demo",
            interval_seconds=0.15,
            publisher=pub,
        )

        gate = threading.Event()
        # Saturate default asyncio threadpool briefly while dedicated simulator executor runs freely
        blockers = [asyncio.create_task(asyncio.to_thread(gate.wait, 1.5)) for _ in range(16)]
        try:
            await asyncio.sleep(0.05)
            await sim.start()
            await asyncio.sleep(0.7)
            self.assertGreaterEqual(sim.ticks_completed, 3)
        finally:
            gate.set()
            await asyncio.gather(*blockers, return_exceptions=True)
            await sim.stop()
            await pub.close()
            await mgr.shutdown()
            eng.dispose()


class Phase104AICommentaryProviderTests(unittest.TestCase):
    def test_independent_commentary_providers_compact_prompt_and_honest_fallback(self):
        cfg_groq = Settings(
            DATABASE_URL="sqlite:///./x.db",
            JWT_SECRET_KEY="s" * 32,
            COMMENTARY_PROVIDER="groq",
            GROQ_API_KEY="groq-test-key",
            MODERATION_PROVIDER="gemini",
            MODERATION_API_KEY="gem-test-key",
        )
        client_groq = build_commentary_client(cfg_groq)
        self.assertIsInstance(client_groq, OpenAICompatibleJsonClient)
        self.assertEqual(client_groq.model, "llama-3.1-8b-instant")

        cfg_local = Settings(
            DATABASE_URL="sqlite:///./x.db",
            JWT_SECRET_KEY="s" * 32,
            COMMENTARY_PROVIDER="openai_compatible",
            COMMENTARY_BASE_URL="http://127.0.0.1:11434/v1",
            COMMENTARY_MODEL="llama3.2:1b",
        )
        client_local = build_commentary_client(cfg_local)
        self.assertIsInstance(client_local, OpenAICompatibleJsonClient)
        self.assertEqual(client_local.endpoint, "http://127.0.0.1:11434/v1/chat/completions")

        cfg_gem = Settings(
            DATABASE_URL="sqlite:///./x.db",
            JWT_SECRET_KEY="s" * 32,
            COMMENTARY_PROVIDER="gemini",
            COMMENTARY_API_KEY="gem-comm-key",
        )
        client_gem = build_commentary_client(cfg_gem)
        self.assertIsInstance(client_gem, GeminiClient)

        snap = {
            "match_id": "demo",
            "seq": 12,
            "match_cycle_id": 1,
            "innings": 1,
            "delivery_notation": "1.6",
            "batter": "Aarav Mehta",
            "bowler": "Vikram Nair",
            "batting_team": "KST",
            "runs_off_bat": 4,
            "extra_runs": 0,
            "extra_type": None,
            "total_runs": 4,
            "is_wicket": False,
            "wicket_type": None,
            "dismissed_player": None,
            "is_legal_delivery": True,
            "score_runs": 18,
            "score_wickets": 1,
            "score_overs": "2.0",
            "target_score": None,
            "match_result": None,
        }
        compact = compact_ball_facts_for_prompt(snap)
        self.assertNotIn("match_id", compact)
        self.assertNotIn("extra", compact)
        self.assertNotIn("wicket", compact)
        self.assertLess(len(json.dumps(compact)), len(json.dumps(snap)))

        # Fallback stays honestly labeled 'fallback' when no client or error occurs
        txt, src = generate_ball_commentary(snap, None)
        self.assertEqual(src, "fallback")
        self.assertEqual(txt, generate_factual_ball_commentary(snap))

        # Valid LLM output is labeled 'ai'
        with patch.object(
            client_groq,
            "generate_json",
            return_value=GeminiJsonResult(
                data={"commentary": "Mehta leans into a crisp cover drive for four!"},
                model="llama-3.1-8b-instant",
                finish_reason="stop",
            ),
        ):
            ai_txt, ai_src = generate_ball_commentary(snap, client_groq)
            self.assertEqual(ai_src, "ai")
            self.assertIn("cover drive", ai_txt)
