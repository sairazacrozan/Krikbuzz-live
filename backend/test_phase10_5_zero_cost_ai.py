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
    generate_ball_commentary,
    generate_factual_ball_commentary,
    is_key_commentary_moment,
    snapshot_ball_for_commentary,
    validate_ball_commentary,
)
from app.services.commentary_worker import AICommentaryCoordinator
from app.services.gemini_client import (
    GeminiJsonResult,
    GeminiUnavailableError,
    OpenAICompatibleJsonClient,
    RedisDistributedQuotaCoordinator,
    SharedGeminiQuotaCoordinator,
    build_commentary_client,
    extract_json_object,
)
from app.simulation import DeliveryOutcome, generate_next_delivery
from app.simulation.rosters import TEAM_ROSTERS
from tests.fake_redis import FakeRespRedisServer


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
        # Reusing client factory in-process preserves the same RPM/RPD counter across balls
        client1 = build_commentary_client(cfg)
        client2 = build_commentary_client(cfg)
        self.assertIsNotNone(client1)
        self.assertIs(client1.quota, client2.quota)
        client1.quota.reset()

        # Daily limit (3) blocks 4th call without burning HTTP 429s
        self.assertTrue(client1.quota.try_enter(high_priority=False))
        client1.quota.exit(high_priority=False)
        self.assertTrue(client1.quota.try_enter(high_priority=False))
        client1.quota.exit(high_priority=False)
        self.assertTrue(client2.quota.try_enter(high_priority=False))
        client2.quota.exit(high_priority=False)
        self.assertFalse(client1.quota.try_enter(high_priority=False))
        snap = client1.quota.snapshot()
        self.assertEqual(snap["background_calls_last_24h"], 3)
        self.assertEqual(snap["background_rpd_limit"], 3)
        # High priority moderation / Ask the Match is never starved by daily background cap
        self.assertTrue(client1.quota.try_enter(high_priority=True))
        client1.quota.exit(high_priority=True)
        client1.quota.reset()

    def test_gpt_oss_20b_reasoning_tokens_completion_params_and_json_parsing(self):
        captured_bodies: list[dict] = []

        class FakeResp:
            def __init__(self, payload: dict):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(self._payload).encode("utf-8")

        captured_headers: list[dict] = []

        def fake_urlopen(req, timeout=8.0):
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            captured_headers.append({k.lower(): v for k, v in req.header_items()})
            return FakeResp(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "reasoning": "Batter hit 4 off Nair.",
                                "content": '{"commentary":"Sharp cut behind point for FOUR!"}',
                            },
                        }
                    ]
                }
            )

        quota = SharedGeminiQuotaCoordinator(max_concurrent=2, background_rpm_limit=8, background_rpd_limit=90)
        client = OpenAICompatibleJsonClient(
            endpoint="https://api.groq.com/openai/v1/chat/completions",
            model="openai/gpt-oss-20b",
            api_key="dummy-groq",
            quota_coordinator=quota,
            provider_label="groq",
        )
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client.generate_json(
                system_prompt="Return JSON {\"commentary\":\"...\"}",
                user_prompt="<d>{}</d>",
                high_priority=False,
                max_output_tokens=110,
                temperature=0.4,
            )

        self.assertEqual(res.data["commentary"], "Sharp cut behind point for FOUR!")
        self.assertEqual(captured_bodies[0]["model"], "openai/gpt-oss-20b")
        self.assertEqual(captured_bodies[0]["reasoning_effort"], "low")
        self.assertGreaterEqual(captured_bodies[0]["max_completion_tokens"], 400)
        self.assertNotIn("max_tokens", captured_bodies[0])
        self.assertEqual(captured_bodies[0]["response_format"], {"type": "json_object"})
        self.assertEqual(captured_headers[0].get("user-agent"), "KrikbuzzLive-API/1.0")

        # Reasoning <think> wrappers are stripped cleanly if returned inline
        parsed_think = extract_json_object('<think>checking score</think>\n{"commentary":"Clean strike!"}')
        self.assertEqual(parsed_think["commentary"], "Clean strike!")

        # Empty content caused by length truncation fails safely to fallback
        def fake_truncated_urlopen(req, timeout=8.0):
            return FakeResp({"choices": [{"finish_reason": "length", "message": {"content": None}}]})

        with patch("urllib.request.urlopen", side_effect=fake_truncated_urlopen):
            with self.assertRaises(GeminiUnavailableError):
                client.generate_json(
                    system_prompt="Return JSON",
                    user_prompt="hi",
                    high_priority=False,
                )

    def test_redis_quota_enforces_8_rpm_and_90_rpd_across_workers_and_restarts(self):
        import redis

        srv = FakeRespRedisServer()
        srv.start()
        r = redis.Redis.from_url(srv.url, decode_responses=True)
        try:
            # Worker 1 & Worker 2 share 8 RPM across workers
            w1 = RedisDistributedQuotaCoordinator(
                r, key_prefix="p105q", scope="commentary", background_rpm_limit=8, background_rpd_limit=10
            )
            w2 = RedisDistributedQuotaCoordinator(
                r, key_prefix="p105q", scope="commentary", background_rpm_limit=8, background_rpd_limit=10
            )
            for idx in range(8):
                coord = w1 if idx % 2 == 0 else w2
                self.assertTrue(coord.try_enter(high_priority=False), f"call {idx} should succeed")
                coord.exit(high_priority=False)
            # 9th call inside 60s window blocked by 8 RPM across workers
            self.assertFalse(w2.try_enter(high_priority=False))

            # Simulate restart by clearing RPM key (minute elapsed) and instantiating a brand new coordinator;
            # rolling 24h RPD still holds 8 used entries in Redis and caps total at RPD=10!
            r.delete("p105q:ai:commentary:bg_rpm")
            w_restarted = RedisDistributedQuotaCoordinator(
                r, key_prefix="p105q", scope="commentary", background_rpm_limit=8, background_rpd_limit=10
            )
            for idx in range(2):
                self.assertTrue(w_restarted.try_enter(high_priority=False), f"post-restart call {idx} should succeed")
                w_restarted.exit(high_priority=False)
            # 11th total call in 24h blocked even after worker restart!
            self.assertFalse(w_restarted.try_enter(high_priority=False))
        finally:
            r.close()
            srv.stop()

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
                    model="openai/gpt-oss-20b",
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

    def test_rejects_production_hallucinations_innings_end_and_catcher_name(self):
        # Reproduce Case 1 (seq 26283): claiming innings ended when 5 wickets fallen
        snap_26283 = {
            "match_id": "demo",
            "seq": 26283,
            "match_cycle_id": 111,
            "innings": 1,
            "delivery_notation": "7.1",
            "batter": "Harsh Vardhan",
            "bowler": "Surya Krishnan",
            "batting_team": "KST",
            "bowling_team": "CRY",
            "runs_off_bat": 0,
            "extra_runs": 0,
            "extra_type": None,
            "total_runs": 0,
            "is_wicket": True,
            "wicket_type": "bowled",
            "dismissed_player": "Harsh Vardhan",
            "is_legal_delivery": True,
            "score_runs": 62,
            "score_wickets": 5,
            "score_overs": "7.1",
            "target_score": None,
            "innings_ended": False,
            "match_ended": False,
            "match_result": None,
        }

        class StubHallucinationClient:
            def __init__(self, line: str):
                self._line = line

            def generate_json(self, **_kwargs):
                return GeminiJsonResult(
                    data={"commentary": self._line},
                    model="openai/gpt-oss-20b",
                    finish_reason="stop",
                )

        bad_innings_end = (
            "Harsh Vardhan is out, bowled by Surya Krishnan, ending KST's innings at 62/5 after 7.1 overs."
        )
        txt1, src1 = generate_ball_commentary(snap_26283, StubHallucinationClient(bad_innings_end))
        self.assertEqual(src1, "fallback")
        self.assertEqual(txt1, generate_factual_ball_commentary(snap_26283))

        # Reproduce Case 2 (seq 26290): inventing catcher Anirudh Gokhale on a caught dismissal
        snap_26290 = {
            "match_id": "demo",
            "seq": 26290,
            "match_cycle_id": 111,
            "innings": 1,
            "delivery_notation": "8.2",
            "batter": "Siddharth Iyer",
            "bowler": "Tejas Kulkarni",
            "batting_team": "KST",
            "bowling_team": "CRY",
            "runs_off_bat": 0,
            "extra_runs": 0,
            "extra_type": None,
            "total_runs": 0,
            "is_wicket": True,
            "wicket_type": "caught",
            "dismissed_player": "Siddharth Iyer",
            "is_legal_delivery": True,
            "score_runs": 70,
            "score_wickets": 6,
            "score_overs": "8.2",
            "target_score": None,
            "innings_ended": False,
            "match_ended": False,
            "match_result": None,
        }
        bad_catcher = (
            "Siddharth Iyer is out caught by Anirudh Gokhale in the 8.2nd over, leaving KST at 70/6."
        )
        txt2, src2 = generate_ball_commentary(snap_26290, StubHallucinationClient(bad_catcher))
        self.assertEqual(src2, "fallback")
        self.assertEqual(txt2, generate_factual_ball_commentary(snap_26290))

        # Non-roster invented catcher & mismatched dismissal & wrong score also rejected
        self.assertFalse(validate_ball_commentary("Siddharth Iyer caught by Rahul Kapoor at 70/6.", snap_26290))
        self.assertFalse(validate_ball_commentary("Siddharth Iyer departs lbw at 70/6 in 8.2 overs.", snap_26290))
        self.assertFalse(validate_ball_commentary("Siddharth Iyer is out caught at 99/6 in 8.2 overs.", snap_26290))

        # Grounded caught commentary without invented fielder is accepted as AI
        valid_caught = "Tejas Kulkarni strikes! Siddharth Iyer is caught out cleanly, leaving KST at 70/6 in 8.2 overs."
        ok_txt, ok_src = generate_ball_commentary(snap_26290, StubHallucinationClient(valid_caught))
        self.assertEqual(ok_src, "ai")
        self.assertEqual(ok_txt, valid_caught)

        # Confirmed innings_ended=True allows stating the innings concluded (while still rejecting unconfirmed match win)
        snap_all_out = dict(snap_26283, score_wickets=10, innings_ended=True)
        self.assertTrue(
            validate_ball_commentary(
                "Surya Krishnan bowls Harsh Vardhan, wrapping up KST's innings at 62/10 in 7.1 overs.",
                snap_all_out,
            )
        )
        self.assertFalse(
            validate_ball_commentary(
                "Surya Krishnan seals victory as CRY won the match!",
                snap_all_out,
            )
        )

    def test_snapshot_accurately_captures_innings_transition_flags(self):
        from app.models import Match

        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        SL = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
        try:
            with SL() as db:
                seed_demo_match(db)
                match = db.get(Match, "demo")
                match.wickets = 9
                db.commit()
                res = generate_next_delivery(
                    db,
                    match_id="demo",
                    outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
                )
                snap = snapshot_ball_for_commentary(res.ball, res.match)
                self.assertEqual(snap["innings"], 1)
                self.assertEqual(snap["batting_team"], "KST")
                self.assertTrue(snap["innings_ended"])
                self.assertFalse(snap["match_ended"])
        finally:
            eng.dispose()


if __name__ == "__main__":
    unittest.main()
