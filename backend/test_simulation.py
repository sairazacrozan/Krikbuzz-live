import asyncio
import random
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Ball, ExtraType, Match, MatchStatus
from app.seed import seed_demo_match
from app.simulation import (
    DeliveryOutcome,
    DemoMatchSimulator,
    apply_delivery_to_match,
    calculate_current_run_rate,
    calculate_required_run_rate,
    format_overs,
    generate_next_delivery,
    generate_random_delivery_outcome,
)


def _create_isolated_match(db, match_id: str = "demo") -> Match:
    if match_id == "demo":
        match, _ = seed_demo_match(db)
        return match

    match = Match(
        id=match_id,
        team_a_name="Krikbuzz Strikers",
        team_a_short="KST",
        team_b_name="Coastal Royals",
        team_b_short="CRY",
        status=MatchStatus.UPCOMING,
        current_innings=1,
        batting_team="KST",
        bowling_team="CRY",
    )
    db.add(match)
    db.commit()
    db.refresh(match)
    return match


class SimulationUnitTests(unittest.TestCase):
    """Deterministic unit tests for cricket scoring rules, persistence, and recovery."""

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

    def tearDown(self):
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def test_dots_boundaries_strike_rotation_and_run_rates(self):
        with self.SessionLocal() as db:
            _create_isolated_match(db)

            # Ball 1: Dot ball -> strike stays
            r1 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=0))
            self.assertEqual(r1.ball.seq, 1)
            self.assertEqual(r1.match.runs, 0)
            self.assertEqual(r1.match.legal_balls, 1)
            self.assertEqual(r1.match.striker_name, "Aarav Sharma")

            # Ball 2: Single -> strike rotates to Rohan Verma
            r2 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=1))
            self.assertEqual(r2.match.runs, 1)
            self.assertEqual(r2.match.legal_balls, 2)
            self.assertEqual(r2.match.striker_name, "Rohan Verma")
            self.assertEqual(r2.match.non_striker_name, "Aarav Sharma")

            # Ball 3: Four -> strike stays with Rohan Verma
            r3 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=4))
            self.assertEqual(r3.match.runs, 5)
            self.assertEqual(r3.match.striker_name, "Rohan Verma")

            # Ball 4: Triple -> strike rotates back to Aarav Sharma
            r4 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=3))
            self.assertEqual(r4.match.runs, 8)
            self.assertEqual(r4.match.striker_name, "Aarav Sharma")

            # Ball 5: Six -> strike stays with Aarav Sharma
            r5 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=6))
            self.assertEqual(r5.match.runs, 14)
            self.assertEqual(r5.match.legal_balls, 5)
            self.assertEqual(format_overs(r5.match.legal_balls), "0.5")
            self.assertAlmostEqual(calculate_current_run_rate(14, 5), 16.8)
            self.assertEqual(calculate_current_run_rate(0, 0), 0.0)
            self.assertIsNone(calculate_required_run_rate(None, 14, 5))

    def test_wides_no_balls_free_hit_and_byes(self):
        with self.SessionLocal() as db:
            _create_isolated_match(db)

            # Wide: does not increment legal_balls
            w = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(
                    extra_runs=1,
                    extra_type=ExtraType.WIDE,
                    is_legal_delivery=False,
                ),
            )
            self.assertEqual(w.match.runs, 1)
            self.assertEqual(w.match.legal_balls, 0)
            self.assertFalse(w.ball.is_legal_delivery)
            self.assertEqual(w.ball.over_number, 0)
            self.assertEqual(w.ball.ball_in_over, 1)

            # No-ball with 4 off bat: 5 runs, sets free hit, legal_balls still 0
            nb = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(
                    runs_off_bat=4,
                    extra_runs=1,
                    extra_type=ExtraType.NO_BALL,
                    is_legal_delivery=False,
                ),
            )
            self.assertEqual(nb.match.runs, 6)
            self.assertEqual(nb.match.legal_balls, 0)
            self.assertTrue(nb.match.is_free_hit)

            # Ordinary dismissal on free hit is rejected without mutating DB
            with self.assertRaises(ValueError):
                generate_next_delivery(
                    db,
                    outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
                )
            match_check = db.get(Match, "demo")
            self.assertEqual(match_check.latest_seq, 2)
            self.assertTrue(match_check.is_free_hit)

            # Random generator must never emit wickets on free hit
            rng = random.Random(42)
            for _ in range(50):
                sampled = generate_random_delivery_outcome(is_free_hit=True, rng=rng)
                self.assertFalse(sampled.is_wicket)

            # Wide on free hit preserves free hit
            w2 = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(
                    extra_runs=1,
                    extra_type=ExtraType.WIDE,
                    is_legal_delivery=False,
                ),
            )
            self.assertTrue(w2.match.is_free_hit)

            # Leg-bye is a legal delivery and clears free hit, 1 run swaps strike
            lb = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(extra_runs=1, extra_type=ExtraType.LEG_BYE),
            )
            self.assertEqual(lb.match.runs, 8)
            self.assertEqual(lb.match.legal_balls, 1)
            self.assertFalse(lb.match.is_free_hit)
            self.assertEqual(lb.match.striker_name, "Rohan Verma")

            # Bye is a legal delivery, 2 runs keeps strike
            bye = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(extra_runs=2, extra_type=ExtraType.BYE),
            )
            self.assertEqual(bye.match.runs, 10)
            self.assertEqual(bye.match.legal_balls, 2)
            self.assertEqual(bye.match.striker_name, "Rohan Verma")

    def test_over_completion_and_bowler_rotation(self):
        with self.SessionLocal() as db:
            _create_isolated_match(db)

            for i in range(6):
                # 5 dots, 6th ball is 1 run -> net odd runs (1) + end-of-over swap = striker back
                runs = 1 if i == 5 else 0
                res = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=runs))

            self.assertEqual(res.match.legal_balls, 6)
            self.assertEqual(format_overs(res.match.legal_balls), "1.0")
            self.assertEqual(res.match.bowler_index, 1)
            self.assertEqual(res.match.current_bowler_name, "Deepak Chawla")
            # Ball 6 scored 1 (Aarav -> Rohan), then over-end swap (Rohan -> Aarav)
            self.assertEqual(res.match.striker_name, "Aarav Sharma")

    def test_wickets_batter_replacement_and_all_out_innings_transition(self):
        with self.SessionLocal() as db:
            _create_isolated_match(db)

            r1 = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(is_wicket=True, wicket_type="caught"),
            )
            self.assertEqual(r1.match.wickets, 1)
            self.assertEqual(r1.ball.dismissed_player, "Aarav Sharma")
            self.assertEqual(r1.match.striker_name, "Karan Malhotra")
            self.assertEqual(r1.match.next_batter_index, 3)

            # Score 14 runs then take remaining 9 wickets -> all out at 14/10
            generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=6))
            generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=4))
            generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=4))

            for _ in range(8):
                generate_next_delivery(
                    db,
                    outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
                )

            final_inn1 = generate_next_delivery(
                db,
                outcome=DeliveryOutcome(is_wicket=True, wicket_type="lbw"),
            )

            # Last ball of innings 1 retains innings 1 snapshot
            self.assertEqual(final_inn1.ball.innings, 1)
            self.assertEqual(final_inn1.ball.score_runs, 14)
            self.assertEqual(final_inn1.ball.score_wickets, 10)
            self.assertEqual(final_inn1.ball.score_legal_balls, 13)

            # Match has transitioned to innings 2
            self.assertEqual(final_inn1.match.status, MatchStatus.LIVE)
            self.assertEqual(final_inn1.match.current_innings, 2)
            self.assertEqual(final_inn1.match.first_innings_total, 14)
            self.assertEqual(final_inn1.match.target_score, 15)
            self.assertEqual(final_inn1.match.batting_team, "CRY")
            self.assertEqual(final_inn1.match.bowling_team, "KST")
            self.assertEqual(final_inn1.match.runs, 0)
            self.assertEqual(final_inn1.match.wickets, 0)
            self.assertEqual(final_inn1.match.legal_balls, 0)
            self.assertEqual(final_inn1.match.striker_name, "Yashwardhan Nair")

    def test_twenty_over_innings_chase_defense_tie_and_cycle_reset(self):
        with self.SessionLocal() as db:
            _create_isolated_match(db)

            # Complete 20 overs (120 balls) in Innings 1 with 120 runs (1 per ball)
            for _ in range(119):
                generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=1))
            end_inn1 = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=1))

            self.assertEqual(end_inn1.ball.innings, 1)
            self.assertEqual(end_inn1.ball.over_number, 19)
            self.assertEqual(end_inn1.ball.ball_in_over, 6)
            self.assertEqual(end_inn1.ball.score_legal_balls, 120)
            self.assertEqual(end_inn1.match.current_innings, 2)
            self.assertEqual(end_inn1.match.first_innings_total, 120)
            self.assertEqual(end_inn1.match.target_score, 121)

            # Check RRR before and during chase
            self.assertAlmostEqual(calculate_required_run_rate(121, 0, 0), 6.05)

            # Chase 121 in 21 balls (twenty 6s + one 1 = 121)
            for _ in range(20):
                generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=6))
            win_ball = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=1))

            self.assertEqual(win_ball.match.status, MatchStatus.COMPLETED)
            self.assertEqual(win_ball.match.result, "CRY won by 10 wickets")
            self.assertEqual(win_ball.ball.innings, 2)
            self.assertEqual(win_ball.ball.score_runs, 121)
            self.assertAlmostEqual(calculate_required_run_rate(121, 121, 21), 0.0)
            self.assertIsNone(calculate_required_run_rate(121, 110, 120))

            seq_before_reset = win_ball.match.latest_seq

            # Next delivery on COMPLETED match begins cycle 2 without resetting seq or deleting balls
            cycle2_ball = generate_next_delivery(db, outcome=DeliveryOutcome(runs_off_bat=4))
            self.assertTrue(cycle2_ball.started_new_cycle)
            self.assertEqual(cycle2_ball.match.match_cycle_id, 2)
            self.assertEqual(cycle2_ball.match.status, MatchStatus.LIVE)
            self.assertEqual(cycle2_ball.match.current_innings, 1)
            self.assertEqual(cycle2_ball.match.runs, 4)
            self.assertEqual(cycle2_ball.ball.seq, seq_before_reset + 1)
            self.assertEqual(cycle2_ball.ball.match_cycle_id, 2)

            total_balls = db.scalars(select(Ball).order_by(Ball.seq.asc())).all()
            self.assertEqual(len(total_balls), seq_before_reset + 1)
            self.assertEqual([b.seq for b in total_balls], list(range(1, seq_before_reset + 2)))

    def test_defending_victory_and_tied_match_outcomes(self):
        with self.SessionLocal() as db:
            # Defending win
            m_def = _create_isolated_match(db, match_id="defend_test")
            m_def.status = MatchStatus.LIVE
            m_def.current_innings = 2
            m_def.first_innings_total = 100
            m_def.target_score = 101
            m_def.batting_team = "CRY"
            m_def.bowling_team = "KST"
            m_def.runs = 95
            m_def.wickets = 9
            db.commit()

            res_def = generate_next_delivery(
                db,
                match_id="defend_test",
                outcome=DeliveryOutcome(is_wicket=True, wicket_type="bowled"),
            )
            self.assertEqual(res_def.match.status, MatchStatus.COMPLETED)
            self.assertEqual(res_def.match.result, "KST won by 5 runs")

            # Tied match
            m_tie = _create_isolated_match(db, match_id="tie_test")
            m_tie.status = MatchStatus.LIVE
            m_tie.current_innings = 2
            m_tie.first_innings_total = 100
            m_tie.target_score = 101
            m_tie.batting_team = "CRY"
            m_tie.bowling_team = "KST"
            m_tie.runs = 100
            m_tie.legal_balls = 119
            db.commit()

            res_tie = generate_next_delivery(
                db,
                match_id="tie_test",
                outcome=DeliveryOutcome(runs_off_bat=0),
            )
            self.assertEqual(res_tie.match.status, MatchStatus.COMPLETED)
            self.assertEqual(res_tie.match.result, "Match tied")

    def test_restart_recovery_and_transaction_rollback(self):
        # First "process" session bowls 2 balls and leaves free hit active
        with self.SessionLocal() as db1:
            _create_isolated_match(db1)
            generate_next_delivery(db1, outcome=DeliveryOutcome(runs_off_bat=1))
            generate_next_delivery(
                db1,
                outcome=DeliveryOutcome(
                    extra_runs=1,
                    extra_type=ExtraType.NO_BALL,
                    is_legal_delivery=False,
                ),
            )

        # Simulate failure during commit -> must roll back atomically
        with self.SessionLocal() as db_err:
            with patch.object(db_err, "commit", side_effect=RuntimeError("simulated DB failure")):
                with self.assertRaises(RuntimeError):
                    generate_next_delivery(db_err, outcome=DeliveryOutcome(runs_off_bat=4))

        # Fresh session ("after restart") resumes from persisted state intact
        with self.SessionLocal() as db2:
            persisted = db2.get(Match, "demo")
            self.assertEqual(persisted.runs, 2)
            self.assertEqual(persisted.legal_balls, 1)
            self.assertEqual(persisted.latest_seq, 2)
            self.assertTrue(persisted.is_free_hit)
            self.assertEqual(persisted.striker_name, "Rohan Verma")

            resumed = generate_next_delivery(db2, outcome=DeliveryOutcome(runs_off_bat=6))
            self.assertEqual(resumed.ball.seq, 3)
            self.assertEqual(resumed.match.runs, 8)
            self.assertEqual(resumed.match.legal_balls, 2)
            self.assertFalse(resumed.match.is_free_hit)


class SimulatorWorkerTests(unittest.IsolatedAsyncioTestCase):
    """Bounded async lifecycle and delivery-interval measurement tests."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
        )

    def tearDown(self):
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    async def test_background_simulator_interval_and_clean_shutdown(self):
        simulator = DemoMatchSimulator(
            session_factory=self.SessionLocal,
            engine=self.engine,
            interval_seconds=2.0,
        )

        await simulator.start()
        self.assertTrue(simulator.is_running)

        # Bounded ~4.5s window: expect 3 deliveries (~0s, ~2.0s, ~4.0s)
        await asyncio.sleep(4.5)
        await simulator.stop(timeout_seconds=3.0)

        self.assertFalse(simulator.is_running)
        self.assertGreaterEqual(simulator.ticks_completed, 2)
        self.assertIsNone(simulator.last_error)

        # Verify lease release on stop allows a second simulator to take over
        secondary = DemoMatchSimulator(
            session_factory=self.SessionLocal,
            engine=self.engine,
            interval_seconds=2.0,
        )
        takeover = secondary.run_once_sync()
        self.assertIsNotNone(takeover)
        # While secondary holds the active lease, a third simulator skips
        third = DemoMatchSimulator(
            session_factory=self.SessionLocal,
            engine=self.engine,
            interval_seconds=2.0,
        )
        self.assertIsNone(third.run_once_sync())
        secondary._release_ownership_sync()

        with self.SessionLocal() as db:
            balls = db.scalars(
                select(Ball).where(Ball.match_id == "demo").order_by(Ball.seq.asc())
            ).all()
            self.assertEqual(len(balls), simulator.ticks_completed + 1)
            self.assertEqual([b.seq for b in balls], list(range(1, len(balls) + 1)))

            if len(balls) >= 2:
                intervals = [
                    (balls[i].created_at - balls[i - 1].created_at).total_seconds()
                    for i in range(1, len(balls))
                ]
                for delta in intervals:
                    # SQLite func.now() has 1-second resolution; verify <= 3.0s
                    self.assertLessEqual(delta, 3.0)

    async def test_fastapi_lifespan_seeds_and_runs_simulator(self):
        import app.main as main_module

        with (
            patch.object(main_module, "SessionLocal", self.SessionLocal),
            patch.object(main_module, "engine", self.engine),
            patch.object(main_module.settings, "REDIS_ENABLED", False),
            patch.object(main_module.settings, "SIMULATOR_ENABLED", True),
            patch.object(main_module.settings, "SIMULATOR_INTERVAL_SECONDS", 0.2),
        ):
            async with main_module.lifespan(main_module.app):
                await asyncio.sleep(0.55)
                simulator = main_module.app.state.simulator
                self.assertTrue(simulator.is_running)

            self.assertFalse(main_module.app.state.simulator.is_running)

        with self.SessionLocal() as db:
            demo = db.get(Match, "demo")
            self.assertIsNotNone(demo)
            self.assertGreaterEqual(demo.latest_seq, 2)


if __name__ == "__main__":
    unittest.main()
