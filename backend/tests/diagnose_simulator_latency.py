"""Bounded diagnostic measuring Neon PostgreSQL simulator tick phases."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import random
import statistics
import sys
import time
import uuid

from sqlalchemy import delete, select, text

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.database import SessionLocal, engine
from app.models import Ball, Match, MatchStatus
from app.simulation.generator import generate_random_delivery_outcome
from app.simulation.rules import apply_delivery_to_match


def run_diagnostic(ticks: int = 10, target_interval_s: float = 2.0) -> dict:
    match_id = f"diag_{uuid.uuid4().hex[:10]}"
    rng = random.Random(123)
    samples = []

    try:
        # Warm connection pool with 1 query before measuring ticks
        with SessionLocal() as db:
            db.add(
                Match(
                    id=match_id,
                    team_a_name="Krikbuzz Strikers",
                    team_a_short="KST",
                    team_b_name="Coastal Royals",
                    team_b_short="CRY",
                    status=MatchStatus.LIVE,
                    current_innings=1,
                    batting_team="KST",
                    bowling_team="CRY",
                )
            )
            db.commit()

        prev_commit_t: float | None = None

        for idx in range(ticks):
            tick_start = time.perf_counter()

            with SessionLocal() as db:
                t0 = time.perf_counter()
                db.execute(
                    text(
                        "SELECT set_config('lock_timeout', '3000ms', true), "
                        "set_config('statement_timeout', '5000ms', true)"
                    )
                )
                t_set_config = (time.perf_counter() - t0) * 1000.0

                t1 = time.perf_counter()
                match = db.scalar(
                    select(Match).where(Match.id == match_id).with_for_update()
                )
                t_for_update = (time.perf_counter() - t1) * 1000.0

                outcome = generate_random_delivery_outcome(
                    is_free_hit=match.is_free_hit,
                    rng=rng,
                )
                ball = apply_delivery_to_match(match, outcome)
                db.add(ball)

                t2 = time.perf_counter()
                db.commit()
                commit_done = time.perf_counter()
                t_commit = (commit_done - t2) * 1000.0

            total_tick_ms = (commit_done - tick_start) * 1000.0
            inter_delivery_ms = (
                (commit_done - prev_commit_t) * 1000.0
                if prev_commit_t is not None
                else None
            )
            prev_commit_t = commit_done

            samples.append(
                {
                    "tick": idx + 1,
                    "set_config_and_checkout_ms": round(t_set_config, 2),
                    "select_for_update_ms": round(t_for_update, 2),
                    "insert_update_commit_ms": round(t_commit, 2),
                    "total_db_tick_ms": round(total_tick_ms, 2),
                    "inter_delivery_ms": round(inter_delivery_ms, 2) if inter_delivery_ms is not None else None,
                }
            )

            elapsed_s = time.perf_counter() - tick_start
            sleep_s = max(0.05, target_interval_s - elapsed_s)
            if idx < ticks - 1:
                time.sleep(sleep_s)

        def summarize(key: str) -> dict:
            vals = [s[key] for s in samples if s[key] is not None]
            return {
                "min_ms": round(min(vals), 2),
                "avg_ms": round(statistics.fmean(vals), 2),
                "median_ms": round(statistics.median(vals), 2),
                "max_ms": round(max(vals), 2),
            }

        return {
            "ticks": ticks,
            "target_interval_s": target_interval_s,
            "pool_size": engine.pool.size(),
            "summary": {
                "set_config_and_checkout": summarize("set_config_and_checkout_ms"),
                "select_for_update": summarize("select_for_update_ms"),
                "insert_update_commit": summarize("insert_update_commit_ms"),
                "total_db_tick": summarize("total_db_tick_ms"),
                "inter_delivery": summarize("inter_delivery_ms"),
            },
            "samples": samples,
        }
    finally:
        with SessionLocal() as cleanup_db:
            cleanup_db.execute(delete(Ball).where(Ball.match_id == match_id))
            cleanup_db.execute(delete(Match).where(Match.id == match_id))
            cleanup_db.commit()


if __name__ == "__main__":
    print(json.dumps(run_diagnostic(), indent=2))
