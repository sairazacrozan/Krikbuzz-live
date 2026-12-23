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

        # 3. Concurrent automatic simulator + manual admin deliveries on PostgreSQL
        sim_live = DemoMatchSimulator(
            session_factory=SessionLocal,
            engine=engine,
            match_id=isolated_match_id,
            interval_seconds=2.0,
        )
        start_t = time.monotonic()
        await sim_live.start()

        def manual_burst() -> list[int]:
            manual_seqs = []
            for _ in range(3):
                time.sleep(1.1)
                with SessionLocal() as manual_db:
                    res = generate_next_delivery(
                        manual_db,
                        match_id=isolated_match_id,
                        outcome=DeliveryOutcome(runs_off_bat=2),
                    )
                    if res is not None:
                        manual_seqs.append(res.ball.seq)
            return manual_seqs

        manual_task = asyncio.to_thread(manual_burst)
        await asyncio.sleep(4.6)
        manual_seqs = await manual_task
        await sim_live.stop(timeout_seconds=5.0)
        elapsed_total = time.monotonic() - start_t

        with SessionLocal() as db:
            all_balls = db.scalars(
                select(Ball)
                .where(Ball.match_id == isolated_match_id)
                .order_by(Ball.seq.asc())
            ).all()
            expected_seqs = list(range(1, len(all_balls) + 1))
            assert [b.seq for b in all_balls] == expected_seqs, "Sequence gap or duplicate detected"
            assert len(manual_seqs) == 3
            assert sim_live.ticks_completed >= 2
            print(
                f"Concurrent auto + manual Neon test passed in {elapsed_total:.2f}s: "
                f"auto_ticks={sim_live.ticks_completed}, manual_seqs={manual_seqs}, "
                f"total_monotonic_seqs=1..{len(all_balls)}"
            )
    finally:
        with SessionLocal() as cleanup_db:
            cleanup_db.execute(delete(Ball).where(Ball.match_id == isolated_match_id))
            cleanup_db.execute(delete(Match).where(Match.id == isolated_match_id))
            cleanup_db.commit()
        print(f"Cleaned up isolated test match {isolated_match_id}")


if __name__ == "__main__":
    asyncio.run(run_pg_integration())
