import unittest

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models import Ball, ExtraType, Match, MatchStatus
from app.seed import DEMO_MATCH_ID, seed_demo_match


class MatchBallModelTests(unittest.TestCase):
    """Isolated tests for Match/Ball models, constraints, replay ordering, and seeding."""

    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_sqlite_fks(dbapi_connection, _connection_record):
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

    def test_match_and_ball_creation_and_relationships(self):
        with self.SessionLocal() as db:
            match = Match(
                id="demo",
                team_a_name="Krikbuzz Strikers",
                team_a_short="KST",
                team_b_name="Coastal Royals",
                team_b_short="CRY",
                status=MatchStatus.LIVE,
                current_innings=1,
                batting_team="KST",
                bowling_team="CRY",
            )
            db.add(match)
            db.commit()
            db.refresh(match)

            self.assertEqual(match.id, "demo")
            self.assertEqual(match.runs, 0)
            self.assertEqual(match.wickets, 0)
            self.assertEqual(match.legal_balls, 0)
            self.assertEqual(match.latest_seq, 0)
            self.assertEqual(match.match_cycle_id, 1)
            self.assertIsNotNone(match.created_at)
            self.assertIsNotNone(match.updated_at)

            ball1 = Ball(
                match_id=match.id,
                seq=1,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Aarav Sharma",
                bowler="Vikram Nair",
                runs_off_bat=4,
                extra_runs=0,
                extra_type=None,
                total_runs=4,
                is_wicket=False,
                is_legal_delivery=True,
                score_runs=4,
                score_wickets=0,
                score_legal_balls=1,
            )
            ball2 = Ball(
                match_id=match.id,
                seq=2,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=2,
                batter="Aarav Sharma",
                bowler="Vikram Nair",
                runs_off_bat=0,
                extra_runs=1,
                extra_type=ExtraType.WIDE,
                total_runs=1,
                is_wicket=False,
                is_legal_delivery=False,
                score_runs=5,
                score_wickets=0,
                score_legal_balls=1,
            )
            match.runs = 5
            match.legal_balls = 1
            match.latest_seq = 2

            db.add_all([ball1, ball2])
            db.commit()
            db.refresh(match)
            db.refresh(ball1)

            self.assertEqual(ball1.match.id, "demo")
            self.assertEqual([b.seq for b in match.balls], [1, 2])
            self.assertEqual(ball2.extra_type, ExtraType.WIDE)
            self.assertFalse(ball2.is_legal_delivery)
            self.assertIsNotNone(ball1.created_at)

    def test_foreign_key_enforcement_and_restrict_delete(self):
        with self.SessionLocal() as db:
            orphan_ball = Ball(
                match_id="nonexistent-match",
                seq=1,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Batter",
                bowler="Bowler",
                runs_off_bat=1,
                extra_runs=0,
                total_runs=1,
                is_legal_delivery=True,
                score_runs=1,
                score_wickets=0,
                score_legal_balls=1,
            )
            db.add(orphan_ball)
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

            match, _ = seed_demo_match(db)
            ball = Ball(
                match_id=match.id,
                seq=1,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Aarav Sharma",
                bowler="Vikram Nair",
                runs_off_bat=0,
                extra_runs=0,
                total_runs=0,
                is_wicket=True,
                wicket_type="bowled",
                dismissed_player="Aarav Sharma",
                is_legal_delivery=True,
                score_runs=0,
                score_wickets=1,
                score_legal_balls=1,
            )
            db.add(ball)
            db.commit()

            db.delete(match)
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_duplicate_sequence_rejected(self):
        with self.SessionLocal() as db:
            match, _ = seed_demo_match(db)
            first = Ball(
                match_id=match.id,
                seq=1,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Rohan Verma",
                bowler="Kabir Das",
                runs_off_bat=1,
                extra_runs=0,
                total_runs=1,
                is_legal_delivery=True,
                score_runs=1,
                score_wickets=0,
                score_legal_balls=1,
            )
            db.add(first)
            db.commit()

            duplicate = Ball(
                match_id=match.id,
                seq=1,
                match_cycle_id=2,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Another Batter",
                bowler="Another Bowler",
                runs_off_bat=6,
                extra_runs=0,
                total_runs=6,
                is_legal_delivery=True,
                score_runs=6,
                score_wickets=0,
                score_legal_balls=1,
            )
            db.add(duplicate)
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()

    def test_historical_preservation_and_replay_ordering(self):
        with self.SessionLocal() as db:
            match, _ = seed_demo_match(db)

            # Insert out of Python-list order to confirm SQL ORDER BY seq ASC.
            cycle1_ball2 = Ball(
                match_id=match.id,
                seq=2,
                match_cycle_id=1,
                innings=2,
                over_number=0,
                ball_in_over=1,
                batter="Dev Patel",
                bowler="Arjun Rao",
                runs_off_bat=6,
                extra_runs=0,
                total_runs=6,
                is_legal_delivery=True,
                score_runs=6,
                score_wickets=0,
                score_legal_balls=1,
            )
            cycle1_ball1 = Ball(
                match_id=match.id,
                seq=1,
                match_cycle_id=1,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Aarav Sharma",
                bowler="Vikram Nair",
                runs_off_bat=2,
                extra_runs=0,
                total_runs=2,
                is_legal_delivery=True,
                score_runs=2,
                score_wickets=0,
                score_legal_balls=1,
            )
            cycle2_ball3 = Ball(
                match_id=match.id,
                seq=3,
                match_cycle_id=2,
                innings=1,
                over_number=0,
                ball_in_over=1,
                batter="Aarav Sharma",
                bowler="Vikram Nair",
                runs_off_bat=4,
                extra_runs=0,
                total_runs=4,
                is_legal_delivery=True,
                score_runs=4,
                score_wickets=0,
                score_legal_balls=1,
            )
            match.match_cycle_id = 2
            match.latest_seq = 3
            db.add_all([cycle1_ball2, cycle1_ball1, cycle2_ball3])
            db.commit()

            all_replay = db.scalars(
                select(Ball)
                .where(Ball.match_id == match.id)
                .order_by(Ball.seq.asc())
            ).all()
            self.assertEqual([b.seq for b in all_replay], [1, 2, 3])
            self.assertEqual([b.match_cycle_id for b in all_replay], [1, 1, 2])

            catchup = db.scalars(
                select(Ball)
                .where(Ball.match_id == match.id, Ball.seq > 1)
                .order_by(Ball.seq.asc())
            ).all()
            self.assertEqual([b.seq for b in catchup], [2, 3])

            cycle2_only = db.scalars(
                select(Ball)
                .where(Ball.match_id == match.id, Ball.match_cycle_id == 2)
                .order_by(Ball.seq.asc())
            ).all()
            self.assertEqual([b.seq for b in cycle2_only], [3])

    def test_idempotent_seed_preserves_state_and_history(self):
        with self.SessionLocal() as db:
            match, created_first = seed_demo_match(db)
            self.assertTrue(created_first)
            self.assertEqual(match.id, DEMO_MATCH_ID)

            # Simulate live progress and ball history.
            match.status = MatchStatus.LIVE
            match.runs = 42
            match.wickets = 2
            match.legal_balls = 18
            match.latest_seq = 19
            match.match_cycle_id = 3
            db.add(
                Ball(
                    match_id=match.id,
                    seq=19,
                    match_cycle_id=3,
                    innings=1,
                    over_number=2,
                    ball_in_over=6,
                    batter="Aarav Sharma",
                    bowler="Vikram Nair",
                    runs_off_bat=1,
                    extra_runs=0,
                    total_runs=1,
                    is_legal_delivery=True,
                    score_runs=42,
                    score_wickets=2,
                    score_legal_balls=18,
                )
            )
            db.commit()

            # Re-run seed; must not reset scores, cycle, sequence, or history.
            second_match, created_second = seed_demo_match(db)
            self.assertFalse(created_second)
            self.assertEqual(second_match.status, MatchStatus.LIVE)
            self.assertEqual(second_match.runs, 42)
            self.assertEqual(second_match.wickets, 2)
            self.assertEqual(second_match.legal_balls, 18)
            self.assertEqual(second_match.latest_seq, 19)
            self.assertEqual(second_match.match_cycle_id, 3)

            all_matches = db.scalars(select(Match)).all()
            self.assertEqual(len(all_matches), 1)
            all_balls = db.scalars(select(Ball)).all()
            self.assertEqual(len(all_balls), 1)


if __name__ == "__main__":
    unittest.main()
