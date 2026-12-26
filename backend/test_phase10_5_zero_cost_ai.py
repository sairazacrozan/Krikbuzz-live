"""Phase 10.5 tests: zero-cost quota-aware AI commentary, grounding, source accuracy, and footprint."""

import asyncio
import json
import statistics
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.database import Base
from app.models import Ball
from app.realtime import ConnectionManager
from app.realtime.publisher import InMemoryEventPublisher
from app.seed import seed_demo_match
from app.services.ai_cricket_service import (
    compact_ball_facts_for_prompt,
    generate_factual_ball_commentary,
    is_key_commentary_moment,
    snapshot_ball_for_commentary,
)
from app.services.commentary_worker import AICommentaryCoordinator
from app.services.gemini_client import (
    GeminiJsonResult,
    SharedGeminiQuotaCoordinator,
    build_commentary_client,
)
from app.simulation import DeliveryOutcome, generate_next_delivery
from app.simulation.rosters import TEAM_ROSTERS


class Phase105ZeroCostCommentaryTests(unittest.IsolatedAsyncioTestCase):
    def test_factual_grounding_and_chase_accuracy_never_invents_facts(self):
        known_players = {
            name
            for roster in TEAM_ROSTERS.values()
            for name in (*roster.batters, *roster.bowlers)
        }

        scenarios = [
            {"seq": 1, "innings": 1, "delivery_notation": "0.1", "batter": "Aarav Mehta", "bowler": "Vikram Nair", "runs_off_bat": 0, "extra_runs": 0, "extra_type": None, "total_runs": 0, "is_wicket": False, "score_runs": 0, "score_wickets": 0, "score_overs": "0.1", "target_score": None, "match_result": None},
            {"seq": 2, "innings": 1, "delivery_notation": "0.2", "batter": "Aarav Mehta", "bowler": "Vikram Nair", "runs_off_bat": 4, "extra_runs": 0, "extra_type": None, "total_runs": 4, "is_wicket": False, "score_runs": 4, "score_wickets": 0, "score_overs": "0.2", "target_score": None, "match_result": None},
            {"seq": 3, "innings": 2, "delivery_notation": "1.1", "batter": "Manav Bansal", "bowler": "Pranav Menon", "runs_off_bat": 6, "extra_runs": 0, "extra_type": None, "total_runs": 6, "is_wicket": False, "score_runs": 26, "score_wickets": 1, "score_overs": "1.1", "target_score": 150, "match_result": None},
            {"seq": 4, "innings": 2, "delivery_notation": "1.2", "batter": "Manav Bansal", "bowler": "Pranav Menon", "runs_off_bat": 0, "extra_runs": 1, "extra_type": "no_ball", "total_runs": 1, "is_wicket": False, "score_runs": 27, "score_wickets": 1, "score_overs": "1.1", "target_score": 150, "match_result": None},
            {"seq": 5, "innings": 2, "delivery_notation": "1.2", "batter": "Manav Bansal", "bowler": "Pranav Menon", "runs_off_bat": 0, "extra_runs": 0, "extra_type": None, "total_runs": 0, "is_wicket": True, "wicket_type": "caught", "dismissed_player": "Manav Bansal", "score_runs": 27, "score_wickets": 2, "score_overs": "1.2", "target_score": 150, "match_result": None},
        ]

        for snap in scenarios:
            line = generate_factual_ball_commentary(snap)
            self.assertIn(snap["batter"], line)
            self.assertIn(snap["bowler"], line)
            self.assertIn(f"{snap['score_runs']}/{snap['score_wickets']}", line)
            self.assertLessEqual(len(line), 240)
            # No unreferenced roster players invented
            for p in known_players:
                if p not in (snap["batter"], snap["bowler"], snap.get("dismissed_player")):
                    self.assertNotIn(p, line)
            if snap["innings"] == 2 and snap["target_score"] is not None and not snap["is_wicket"] and not snap["extra_type"]:
                needed = snap["target_score"] - snap["score_runs"]
                self.assertIn(f"{needed} needed", line)

    def test_daily_and_rpm_quota_guards_respect_groq_limits(self):
        cfg = Settings(
            DATABASE_URL="sqlite:///./x.db",
            JWT_SECRET_KEY="s" * 32,
            COMMENTARY_PROVIDER="groq",
            GROQ_API_KEY="dummy-groq",
            COMMENTARY_MODE="major_moments",
            COMMENTARY_RPM_LIMIT=8,
            COMMENTARY_DAILY_LIMIT=3,
        )
        client = build_commentary_client(cfg)
        self.assertIsNotNone(client)

        # Daily limit (3) blocks 4th call without burning HTTP 429s
        self.assertTrue(client.quota.try_enter(high_priority=False))
        client.quota.exit(high_priority=False)
        self.assertTrue(client.quota.try_enter(high_priority=False))
        client.quota.exit(high_priority=False)
        self.assertTrue(client.quota.try_enter(high_priority=False))
        client.quota.exit(high_priority=False)
        self.assertFalse(client.quota.try_enter(high_priority=False))
        snap = client.quota.snapshot()
        self.assertEqual(snap["background_calls_last_24h"], 3)
        self.assertEqual(snap["background_rpd_limit"], 3)
        # High priority moderation / Ask the Match is never starved by daily background cap
        self.assertTrue(client.quota.try_enter(high_priority=True))
        client.quota.exit(high_priority=True)

    def test_moment_filter_modes_distinguish_routine_from_dramatic(self):
        dot = {"is_wicket": False, "runs_off_bat": 0, "match_result": None}
        four = {"is_wicket": False, "runs_off_bat": 4, "match_result": None}
        six = {"is_wicket": False, "runs_off_bat": 6, "match_result": None}
        wicket = {"is_wicket": True, "runs_off_bat": 0, "match_result": None}

        self.assertTrue(is_key_commentary_moment(dot, "all"))
        self.assertFalse(is_key_commentary_moment(dot, "key_moments"))
        self.assertTrue(is_key_commentary_moment(four, "key_moments"))
        self.assertFalse(is_key_commentary_moment(four, "major_moments"))
        self.assertTrue(is_key_commentary_moment(six, "major_moments"))
        self.assertTrue(is_key_commentary_moment(wicket, "major_moments"))
        self.assertFalse(is_key_commentary_moment(wicket, "off"))

    async def test_major_moments_coordinator_conserves_quota_and_labels_honestly(self):
        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

        with SL() as db:
            seed_demo_match(db)

        quota = SharedGeminiQuotaCoordinator(max_concurrent=2, background_rpm_limit=8, background_rpd_limit=5)
        mgr = ConnectionManager()
        pub = InMemoryEventPublisher(mgr)
        llm_calls = 0

        class StubClient:
            def __init__(self):
                self.quota = quota

            def generate_json(self, **_kwargs):
                nonlocal llm_calls
                llm_calls += 1
                return GeminiJsonResult(
                    data={"commentary": "Launched high over deep mid-wicket for a towering six!"},
                    model="llama-3.1-8b-instant",
                    finish_reason="stop",
                )

        stub = StubClient()
        coordinator = AICommentaryCoordinator(
            publisher=pub,
            session_factory=SL,
            client_factory=lambda: stub,
            max_queue_size=12,
        )

        with (
            patch("app.services.commentary_worker.settings.AI_BALL_COMMENTARY_ENABLED", True),
            patch("app.services.commentary_worker.settings.COMMENTARY_MODE", "major_moments"),
        ):
            await coordinator.start()
            try:
                with SL() as db:
                    r_dot = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=0))
                    r_four = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))
                    r_six = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=6))

                coordinator.enqueue_delivery(r_dot)
                coordinator.enqueue_delivery(r_four)
                coordinator.enqueue_delivery(r_six)
                await asyncio.sleep(0.25)

                # Only the six invoked the LLM; dot and four settled immediately as factual fallback
                self.assertEqual(llm_calls, 1)
                with SL() as db:
                    balls = {b.seq: b for b in db.query(Ball).filter(Ball.match_id == "demo").all()}
                    self.assertEqual(balls[1].commentary_source, "fallback")
                    self.assertEqual(balls[2].commentary_source, "fallback")
                    self.assertEqual(balls[3].commentary_source, "ai")
                    self.assertIn("towering six", balls[3].commentary)
            finally:
                await coordinator.stop()
                await mgr.shutdown()
                eng.dispose()

    def test_factual_commentary_latency_and_prompt_compaction_benchmark(self):
        snap = {
            "match_id": "demo",
            "seq": 42,
            "match_cycle_id": 2,
            "innings": 2,
            "delivery_notation": "12.4",
            "batter": "Manav Bansal",
            "bowler": "Pranav Menon",
            "batting_team": "CRY",
            "bowling_team": "KST",
            "runs_off_bat": 4,
            "extra_runs": 0,
            "extra_type": None,
            "total_runs": 4,
            "is_wicket": False,
            "wicket_type": None,
            "dismissed_player": None,
            "is_legal_delivery": True,
            "score_runs": 112,
            "score_wickets": 3,
            "score_overs": "12.4",
            "target_score": 150,
            "match_result": None,
        }
        latencies_us: list[float] = []
        for idx in range(500):
            s = dict(snap, seq=idx)
            t0 = time.perf_counter()
            line = generate_factual_ball_commentary(s)
            latencies_us.append((time.perf_counter() - t0) * 1_000_000.0)
            self.assertTrue(len(line) > 20)

        max_us = max(latencies_us)
        avg_us = statistics.fmean(latencies_us)
        self.assertLess(avg_us, 500.0)
        self.assertLess(max_us, 5000.0)

        raw_bytes = len(json.dumps(snap))
        compact_bytes = len(json.dumps(compact_ball_facts_for_prompt(snap), separators=(",", ":")))
        self.assertLess(compact_bytes, raw_bytes * 0.65)


if __name__ == "__main__":
    unittest.main()
