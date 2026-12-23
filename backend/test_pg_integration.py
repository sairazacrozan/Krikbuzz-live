import asyncio
from concurrent.futures import ThreadPoolExecutor
import time
import uuid

from sqlalchemy import delete, select

from app.database import SessionLocal, engine
from app.models import Ball, Match, MatchStatus
from app.simulation import (
    DeliveryOutcome,
    DemoMatchSimulator,
    generate_next_delivery,
)


async def run_pg_integration() -> None:
    isolated_match_id = f"pg_test_{uuid.uuid4().hex[:12]}"
    print(f"Running isolated PostgreSQL integration test on match_id={isolated_match_id}")

    try:
        with SessionLocal() as db:
            db.add(
                Match(
                    id=isolated_match_id,
                    team_a_name="Krikbuzz Strikers",
                    team_a_short="KST",
                    team_b_name="Coastal Royals",
                    team_b_short="CRY",
                    status=MatchStatus.UPCOMING,
                    current_innings=1,
                    batting_team="KST",
                    bowling_team="CRY",
                )
            )
            db.commit()

        # 1. Concurrent SELECT FOR UPDATE serialization check across 4 threads
        def worker_deliver(_idx: int) -> int:
            with SessionLocal() as thread_db:
                res = generate_next_delivery(
                    thread_db,
                    match_id=isolated_match_id,
                    outcome=DeliveryOutcome(runs_off_bat=1),
                )
                return res.ball.seq

        with ThreadPoolExecutor(max_workers=4) as pool:
            seqs = sorted(pool.map(worker_deliver, range(8)))

        assert seqs == list(range(1, 9)), f"Expected [1..8], got {seqs}"
        print(f"Concurrent SELECT FOR UPDATE passed: seqs={seqs}")

        # 2. Lease ownership check across two simulator instances
        sim_primary = DemoMatchSimulator(
            session_factory=SessionLocal,
            engine=engine,
            match_id=isolated_match_id,
            interval_seconds=2.0,
        )
        sim_secondary = DemoMatchSimulator(
            session_factory=SessionLocal,
            engine=engine,
            match_id=isolated_match_id,
            interval_seconds=2.0,
        )

        primary_res = sim_primary.run_once_sync()
        secondary_res = sim_secondary.run_once_sync()
        assert primary_res is not None and primary_res.ball.seq == 9
        assert secondary_res is None, "Secondary simulator should not acquire lease"
        sim_primary._release_ownership_sync()
        sim_secondary._release_ownership_sync()
        print("PostgreSQL lease ownership passed: secondary skipped while primary held lease")

        # 3. Bounded live delivery interval measurement (~2.0s target, 4.5s window)
        sim_live = DemoMatchSimulator(
            session_factory=SessionLocal,
            engine=engine,
            match_id=isolated_match_id,
            interval_seconds=2.0,
        )
        start_t = time.monotonic()
        await sim_live.start()
        await asyncio.sleep(6.5)
        await sim_live.stop(timeout_seconds=5.0)
        elapsed_total = time.monotonic() - start_t

        with SessionLocal() as db:
            live_balls = db.scalars(
                select(Ball)
                .where(Ball.match_id == isolated_match_id, Ball.seq > 9)
                .order_by(Ball.seq.asc())
            ).all()

            assert len(live_balls) >= 2, f"Expected >=2 live balls, got {len(live_balls)}"
            intervals = [
                round((live_balls[i].created_at - live_balls[i - 1].created_at).total_seconds(), 3)
                for i in range(1, len(live_balls))
            ]
            print(
                f"Live Neon interval test passed in {elapsed_total:.2f}s: "
                f"deliveries={len(live_balls)}, intervals_sec={intervals}"
            )
            for delta in intervals:
                assert delta < 3.0, f"Interval {delta}s exceeded 3.0s limit"

            for sample in live_balls[:2]:
                print(
                    "Sample persisted Ball:",
                    {
                        "id": sample.id,
                        "match_id": sample.match_id,
                        "seq": sample.seq,
                        "match_cycle_id": sample.match_cycle_id,
                        "innings": sample.innings,
                        "over": f"{sample.over_number}.{sample.ball_in_over}",
                        "batter": sample.batter,
                        "bowler": sample.bowler,
                        "runs_off_bat": sample.runs_off_bat,
                        "extra_runs": sample.extra_runs,
                        "extra_type": sample.extra_type.value if sample.extra_type else None,
                        "total_runs": sample.total_runs,
                        "is_wicket": sample.is_wicket,
                        "is_legal_delivery": sample.is_legal_delivery,
                        "score_snapshot": f"{sample.score_runs}/{sample.score_wickets} ({sample.score_legal_balls}b)",
                        "created_at": sample.created_at.isoformat(),
                    },
                )
    finally:
        with SessionLocal() as cleanup_db:
            cleanup_db.execute(delete(Ball).where(Ball.match_id == isolated_match_id))
            cleanup_db.execute(delete(Match).where(Match.id == isolated_match_id))
            cleanup_db.commit()
        print(f"Cleaned up isolated test match {isolated_match_id}")


if __name__ == "__main__":
    asyncio.run(run_pg_integration())
