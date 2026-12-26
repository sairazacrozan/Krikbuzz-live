"""Phase 9 tests: Redis Pub/Sub fanout, reconnect recovery, distributed rate limiting, AI locks, and two-instance failover."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import redis
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
import websockets

from app.config import Settings
from app.core.security import create_access_token, hash_password
from app.database import Base, get_db
from app.main import app
from app.models import Ball, Match, MatchStatus, User, UserRole
from app.realtime import ConnectionManager, RedisEventPublisher
from app.routers.chat import get_moderation_provider
from app.services.commentary_worker import AICommentaryCoordinator
from app.services.gemini_client import GeminiClient, GeminiJsonResult, RedisDistributedQuotaCoordinator
from app.services.moderation_service import ModerationDecision, ModerationProvider
from app.services.rate_limiter import RateLimiterUnavailableError, RedisSlidingWindowRateLimiter
from app.simulation import DeliveryOutcome, generate_next_delivery
from test_auth import call_asgi
from tests.fake_redis import FakeRespRedisServer

BACKEND_DIR = Path(__file__).resolve().parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_json(
    base_url: str,
    method: str,
    path: str,
    token: str | None = None,
    body: dict | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any, dict[str, str]]:
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    headers = {"Accept": "application/json"}
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        payload_bytes = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        data = json.loads(payload_bytes.decode("utf-8")) if payload_bytes else None
        return resp.status, data, resp_headers
    finally:
        conn.close()


class Phase9ConfigAndSafetyTests(unittest.TestCase):
    def test_redis_enabled_without_url_fails_fast(self):
        cfg = Settings(
            DATABASE_URL="sqlite:///./unused.db",
            JWT_SECRET_KEY="test-secret-key",
            REDIS_ENABLED=True,
            REDIS_URL="",
        )
        with self.assertRaises(RuntimeError):
            cfg.validate_redis_configuration()

    def test_redis_disabled_uses_single_instance_mode_and_sanitizes_urls(self):
        cfg = Settings(
            DATABASE_URL="sqlite:///./unused.db",
            JWT_SECRET_KEY="test-secret-key",
            REDIS_ENABLED=False,
            REDIS_URL=None,
        )
        self.assertIsNone(cfg.validate_redis_configuration())

        from app.realtime.redis_client import build_redis_connection_kwargs, sanitize_redis_url

        sanitized = sanitize_redis_url("rediss://default:supersecret@my-redis.upstash.io:6379/0")
        self.assertEqual(sanitized, "rediss://my-redis.upstash.io:6379")
        self.assertNotIn("supersecret", sanitized or "")

        kwargs = build_redis_connection_kwargs("rediss://default:pw@example.com:6379", tls_cert_reqs="required")
        self.assertIn("ssl_cert_reqs", kwargs)


class Phase9DistributedUnitsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.redis_server = FakeRespRedisServer()
        self.redis_server.start()
        self.sync_redis = redis.Redis.from_url(self.redis_server.url, decode_responses=True)

    async def asyncTearDown(self):
        try:
            self.sync_redis.close()
        except Exception:
            pass
        self.redis_server.stop()

    async def test_two_publishers_cross_instance_ordering_dedup_and_reconnect_recovery(self):
        class _RecorderWS:
            def __init__(self) -> None:
                self.events: list[dict] = []

            async def accept(self):
                return None

            async def send_json(self, payload: dict):
                self.events.append(payload)

            async def close(self, code: int = 1000, reason: str = "Normal"):
                return None

        db_store: dict[str, list[dict]] = {"demo": [], "other": []}

        def replay_fetcher(match_id: str, since_seq: int) -> list[dict]:
            return [ev for ev in db_store.get(match_id, []) if int(ev["seq"]) > since_seq]

        mgr_a = ConnectionManager(heartbeat_seconds=30.0)
        mgr_b = ConnectionManager(heartbeat_seconds=30.0)

        pub_a = RedisEventPublisher(
            mgr_a,
            redis_url=self.redis_server.url,
            channel_prefix="testp9",
            replay_fetcher=replay_fetcher,
            reconnect_initial_seconds=0.1,
            reconnect_max_seconds=0.4,
            reorder_flush_delay_seconds=0.08,
        )
        pub_b = RedisEventPublisher(
            mgr_b,
            redis_url=self.redis_server.url,
            channel_prefix="testp9",
            replay_fetcher=replay_fetcher,
            reconnect_initial_seconds=0.1,
            reconnect_max_seconds=0.4,
            reorder_flush_delay_seconds=0.08,
        )
        await pub_a.start()
        await pub_b.start()

        try:
            ws_a = _RecorderWS()
            ws_b = _RecorderWS()
            ws_other = _RecorderWS()
            sub_a = await mgr_a.register(ws_a, "demo", since=0)
            sub_b = await mgr_b.register(ws_b, "demo", since=0)
            sub_other = await mgr_b.register(ws_other, "other", since=0)
            await mgr_a.stream_replay_and_handoff(sub_a, [])
            await mgr_b.stream_replay_and_handoff(sub_b, [])
            await mgr_b.stream_replay_and_handoff(sub_other, [])

            # Initial ball seq=1, then out-of-order seq=3 before seq=2 -> ordered [1, 2, 3] across A and B!
            b1 = {"type": "ball", "match_id": "demo", "seq": 1, "runs": 1}
            b2 = {"type": "ball", "match_id": "demo", "seq": 2, "runs": 4}
            b3 = {"type": "ball", "match_id": "demo", "seq": 3, "runs": 6}
            db_store["demo"].extend([b1, b2, b3])

            await pub_a.publish_delivery("demo", b1)
            await pub_a.publish_delivery("demo", b3)
            await asyncio.sleep(0.02)
            await pub_a.publish_delivery("demo", b2)
            await asyncio.sleep(0.25)

            self.assertEqual([e["seq"] for e in ws_a.events], [1, 2, 3])
            self.assertEqual([e["seq"] for e in ws_b.events], [1, 2, 3])
            self.assertGreaterEqual(pub_a.ignored_self_events, 3)
            self.assertEqual(ws_other.events, [])

            # Cross-instance chat, leaderboard, commentary, summary notifications
            await pub_b.publish_event("demo", {"type": "chat_message", "match_id": "demo", "message": {"id": 1, "text": "Six!"}})
            await pub_a.publish_event("demo", {"type": "leaderboard_update", "match_id": "demo", "delivery_seq": 3, "reason": "over_scored"})
            await pub_b.publish_event("demo", {"type": "commentary_update", "match_id": "demo", "seq": 3, "commentary": "Huge six!", "source": "ai"})
            await pub_a.publish_event("demo", {"type": "innings_summary", "match_id": "demo", "match_cycle_id": 1, "innings": 1, "summary": "Good start", "source": "ai"})
            await asyncio.sleep(0.2)

            a_types = [e["type"] for e in ws_a.events]
            b_types = [e["type"] for e in ws_b.events]
            for expected_type in ("chat_message", "leaderboard_update", "commentary_update", "innings_summary"):
                self.assertIn(expected_type, a_types)
                self.assertIn(expected_type, b_types)

            # Drop Redis subscriber sockets while seq 4 commits -> verify DB reconnect recovery
            b4 = {"type": "ball", "match_id": "demo", "seq": 4, "runs": 1}
            db_store["demo"].append(b4)
            dropped = self.redis_server.drop_all_subscribers()
            self.assertGreaterEqual(dropped, 2)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if (
                    pub_b.reconnect_count >= 1
                    and any(e.get("seq") == 4 for e in ws_b.events)
                    and any(e.get("type") == "sync_required" for e in ws_b.events)
                ):
                    break
                await asyncio.sleep(0.1)

            ball_seqs_b = [e["seq"] for e in ws_b.events if e.get("type") == "ball"]
            self.assertEqual(ball_seqs_b, [1, 2, 3, 4])
            self.assertTrue(any(e.get("type") == "sync_required" for e in ws_b.events))

        finally:
            await pub_a.close()
            await pub_b.close()
            await mgr_a.shutdown()
            await mgr_b.shutdown()

    async def test_publish_failure_while_subscriber_connected_recovers_without_next_ball(self):
        class _RecorderWS:
            def __init__(self) -> None:
                self.events: list[dict] = []

            async def accept(self):
                return None

            async def send_json(self, payload: dict):
                self.events.append(payload)

            async def close(self, code: int = 1000, reason: str = "Normal"):
                return None

        db_store: dict[str, list[dict]] = {"demo": []}

        def replay_fetcher(match_id: str, since_seq: int) -> list[dict]:
            return [ev for ev in db_store.get(match_id, []) if int(ev["seq"]) > since_seq]

        mgr_a = ConnectionManager(heartbeat_seconds=30.0)
        mgr_b = ConnectionManager(heartbeat_seconds=30.0)

        pub_a = RedisEventPublisher(
            mgr_a,
            redis_url=self.redis_server.url,
            channel_prefix="p9idle",
            replay_fetcher=replay_fetcher,
            catchup_interval_seconds=0.2,
        )
        pub_b = RedisEventPublisher(
            mgr_b,
            redis_url=self.redis_server.url,
            channel_prefix="p9idle",
            replay_fetcher=replay_fetcher,
            catchup_interval_seconds=0.2,
        )
        await pub_a.start()
        await pub_b.start()

        try:
            ws_b = _RecorderWS()
            sub_b = await mgr_b.register(ws_b, "demo", since=0)
            await mgr_b.stream_replay_and_handoff(sub_b, [])

            b1 = {"type": "ball", "match_id": "demo", "seq": 1, "runs": 4}
            db_store["demo"].append(b1)
            await pub_a.publish_delivery("demo", b1)

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not any(e.get("seq") == 1 for e in ws_b.events):
                await asyncio.sleep(0.05)

            # Force pub_a outbound publish to fail permanently while pub_b subscriber stays connected!
            async def failing_publish(*_args, **_kwargs):
                raise ConnectionError("Simulated Redis outbound publish outage")

            pub_a._pub_client.publish = failing_publish

            b2 = {"type": "ball", "match_id": "demo", "seq": 2, "runs": 6}
            db_store["demo"].append(b2)
            await pub_a.publish_delivery("demo", b2)

            # NO seq=3 arrives and subscriber never disconnects (reconnect_count stays 0),
            # yet idle DB catchup recovers seq=2 + sync_required!
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if (
                    any(e.get("seq") == 2 for e in ws_b.events if e.get("type") == "ball")
                    and any(e.get("type") == "sync_required" for e in ws_b.events)
                ):
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(pub_b.reconnect_count, 0)
            self.assertEqual([e["seq"] for e in ws_b.events if e.get("type") == "ball"], [1, 2])
            self.assertTrue(any(e.get("type") == "sync_required" for e in ws_b.events))
        finally:
            await pub_a.close()
            await pub_b.close()
            await mgr_a.shutdown()
            await mgr_b.shutdown()

    async def test_stalled_redis_publish_never_delays_simulator_beyond_three_seconds(self):
        from sqlalchemy.pool import StaticPool
        from app.simulation.worker import DemoMatchSimulator

        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
        with LocalSession() as db:
            db.add(Match(id="demo", team_a_name="A", team_a_short="AAA", team_b_name="B", team_b_short="BBB", status=MatchStatus.UPCOMING, current_innings=1, batting_team="AAA", bowling_team="BBB"))
            db.commit()

        mgr = ConnectionManager()
        pub = RedisEventPublisher(
            mgr,
            redis_url=self.redis_server.url,
            channel_prefix="p9stall",
            publish_timeout_seconds=0.2,
        )
        await pub.start()

        async def stalled_publish(*_args, **_kwargs):
            await asyncio.sleep(5.0)

        pub._pub_client.publish = stalled_publish

        sim = DemoMatchSimulator(
            session_factory=LocalSession,
            engine=eng,
            match_id="demo",
            interval_seconds=0.35,
            publisher=pub,
        )
        try:
            t0 = time.monotonic()
            await sim.start()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and sim.ticks_completed < 4:
                await asyncio.sleep(0.05)
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(sim.ticks_completed, 4)
            self.assertLess(elapsed, 3.0)
        finally:
            await sim.stop()
            await pub.close()
            await mgr.shutdown()
            eng.dispose()

    async def test_distributed_rate_limiter_across_instances_and_fail_closed(self):
        lim_a = RedisSlidingWindowRateLimiter(
            self.sync_redis,
            max_attempts=5,
            window_seconds=1.2,
            scope="chat",
            key_prefix="p9rl",
        )
        lim_b = RedisSlidingWindowRateLimiter(
            self.sync_redis,
            max_attempts=5,
            window_seconds=1.2,
            scope="chat",
            key_prefix="p9rl",
        )
        ask_a = RedisSlidingWindowRateLimiter(
            self.sync_redis,
            max_attempts=2,
            window_seconds=1.2,
            scope="ask",
            key_prefix="p9rl",
        )

        # Concurrent bursts across instances A and B -> strictly 5/10 allowed for user 101
        def hit(idx: int):
            limiter = lim_a if idx % 2 == 0 else lim_b
            return limiter.check_and_record(101)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(hit, range(10)))

        allowed_count = sum(1 for r in results if r.allowed)
        rejected = [r for r in results if not r.allowed]
        self.assertEqual(allowed_count, 5)
        self.assertEqual(len(rejected), 5)
        self.assertTrue(all(r.retry_after_seconds >= 1 for r in rejected))

        # Independent user & independent Ask scope still allowed
        self.assertTrue(lim_a.check_and_record(202).allowed)
        self.assertTrue(ask_a.check_and_record(101).allowed)
        self.assertTrue(ask_a.check_and_record(101).allowed)
        self.assertFalse(ask_a.check_and_record(101).allowed)

        # Expired entries slide out cleanly
        await asyncio.sleep(1.3)
        self.assertTrue(lim_b.check_and_record(101).allowed)

        # Redis outage raises RateLimiterUnavailableError (fail closed -> HTTP 503, never unlimited)
        broken_redis = redis.Redis.from_url(f"redis://127.0.0.1:{_free_port()}/0", socket_connect_timeout=0.2, socket_timeout=0.2)
        broken_lim = RedisSlidingWindowRateLimiter(broken_redis, max_attempts=5, window_seconds=10.0)
        with self.assertRaises(RateLimiterUnavailableError):
            broken_lim.check_and_record(101)

        # Verify FastAPI router returns HTTP 503 (fail-closed) when Redis rate limiter is down
        # and enforces 5/10s HTTP 429 even when moderation rejects attempts!
        from sqlalchemy.pool import StaticPool

        class _RejectBadMod(ModerationProvider):
            provider_name = "test-mod"

            def evaluate(self, text: str) -> ModerationDecision:
                if "bad" in text.lower():
                    return ModerationDecision(allowed=False, reason="Rejected", provider="test")
                return ModerationDecision(allowed=True, reason="OK", provider="test")

        eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(bind=eng)
        LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)
        with LocalSession() as db:
            db.add(Match(id="demo", team_a_name="A", team_a_short="AAA", team_b_name="B", team_b_short="BBB", status=MatchStatus.UPCOMING, current_innings=1, batting_team="AAA", bowling_team="BBB"))
            u = User(name="Chat Fan", email="chatp9@example.com", password_hash=hash_password("FanPass@123"), role=UserRole.FAN)
            db.add(u)
            db.commit()
            db.refresh(u)
            tok = create_access_token(u.id)

        def override_db():
            db = LocalSession()
            try:
                yield db
            finally:
                db.close()

        prev_chat_lim = getattr(app.state, "chat_rate_limiter", None)
        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_moderation_provider] = lambda: _RejectBadMod()
        try:
            app.state.chat_rate_limiter = lim_a
            lim_a.reset()
            for i in range(5):
                # Mix accepted and rejected messages: both consume quota!
                msg_text = "bad insult" if i % 2 == 1 else f"Nice shot #{i}"
                st, _, _ = await call_asgi(
                    "POST",
                    "/api/matches/demo/chat",
                    body={"text": msg_text},
                    headers={"Authorization": f"Bearer {tok}"},
                )
                self.assertIn(st, (201, 422))

            st6, hdrs6, _ = await call_asgi(
                "POST",
                "/api/matches/demo/chat",
                body={"text": "Sixth attempt"},
                headers={"Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(st6, 429)
            self.assertIn("retry-after", hdrs6)

            # Fail closed with 503 when Redis becomes unreachable
            app.state.chat_rate_limiter = broken_lim
            st_down, _, _ = await call_asgi(
                "POST",
                "/api/matches/demo/chat",
                body={"text": "While Redis down"},
                headers={"Authorization": f"Bearer {tok}"},
            )
            self.assertEqual(st_down, 503)
        finally:
            if prev_chat_lim is None:
                if hasattr(app.state, "chat_rate_limiter"):
                    delattr(app.state, "chat_rate_limiter")
            else:
                app.state.chat_rate_limiter = prev_chat_lim
            app.dependency_overrides.clear()
            eng.dispose()
        broken_redis.close()

    async def test_lifespan_fails_fast_when_redis_enabled_and_unreachable(self):
        with (
            patch("app.main.settings.REDIS_ENABLED", True),
            patch("app.main.settings.REDIS_URL", f"redis://127.0.0.1:{_free_port()}/0"),
            patch("app.main.settings.REDIS_CONNECT_TIMEOUT_SECONDS", 0.3),
            patch("app.main.settings.REDIS_SOCKET_TIMEOUT_SECONDS", 0.3),
            patch("app.main.settings.SIMULATOR_ENABLED", False),
        ):
            with self.assertRaises(RuntimeError):
                async with app.router.lifespan_context(app):
                    pass

    async def test_distributed_ai_quota_and_commentary_lock_prevents_duplicates(self):
        q_a = RedisDistributedQuotaCoordinator(
            self.sync_redis,
            key_prefix="p9ai",
            background_rpm_limit=1,
            cooldown_seconds=5.0,
        )
        q_b = RedisDistributedQuotaCoordinator(
            self.sync_redis,
            key_prefix="p9ai",
            background_rpm_limit=1,
            cooldown_seconds=5.0,
        )
        # First background call passes on A; second on B hits global RPM=1 budget immediately
        self.assertTrue(q_a.try_enter(high_priority=False))
        q_a.exit(high_priority=False)
        self.assertFalse(q_b.try_enter(high_priority=False))

        # High priority on A shares 429 cooldown with B
        self.assertTrue(q_a.try_enter(high_priority=True))
        q_a.exit(high_priority=True, rate_limited=True)
        self.assertTrue(q_b.in_cooldown())

        # Distributed commentary lock prevents duplicate Gemini calls & skips active pending on startup
        tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db_path = tf.name
        tf.close()
        try:
            eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

            @event.listens_for(eng, "connect")
            def enable_fk(c, _):
                cur = c.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

            Base.metadata.create_all(bind=eng)
            LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

            with LocalSession() as db:
                db.add(Match(id="demo", team_a_name="A", team_a_short="AAA", team_b_name="B", team_b_short="BBB", status=MatchStatus.UPCOMING, current_innings=1, batting_team="AAA", bowling_team="BBB"))
                db.commit()
                res = generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))

            gemini_calls = 0

            def make_client():
                c = GeminiClient(api_key="stub", quota_coordinator=q_a)

                def _gen(**_kw):
                    nonlocal gemini_calls
                    gemini_calls += 1
                    return GeminiJsonResult(data={"commentary": "Crisp four!"}, model="gemini-3.5-flash-lite", finish_reason="STOP")

                c.generate_json = _gen
                return c

            mgr = ConnectionManager()
            pub = RedisEventPublisher(mgr, redis_url=self.redis_server.url, channel_prefix="p9cw")
            await pub.start()
            try:
                c_a = AICommentaryCoordinator(
                    publisher=pub,
                    session_factory=LocalSession,
                    client_factory=make_client,
                    redis_client=self.sync_redis,
                    lock_key_prefix="p9cw",
                    lock_ttl_seconds=20,
                    startup_recovery_min_age_seconds=20.0,
                )
                c_b = AICommentaryCoordinator(
                    publisher=pub,
                    session_factory=LocalSession,
                    client_factory=make_client,
                    redis_client=self.sync_redis,
                    lock_key_prefix="p9cw",
                    lock_ttl_seconds=20,
                    startup_recovery_min_age_seconds=20.0,
                )
                # Starting B while ball seq=1 is newly 'pending' MUST NOT mark it as fallback
                await c_a.start()
                await c_b.start()
                with LocalSession() as db:
                    b1 = db.query(Ball).filter(Ball.match_id == "demo", Ball.seq == 1).one()
                    self.assertEqual(b1.commentary_source, "pending")

                # Enqueue same delivery on both coordinators -> only ONE calls Gemini!
                with (
                    patch("app.services.commentary_worker.settings.AI_BALL_COMMENTARY_ENABLED", True),
                    patch("app.services.commentary_worker.settings.COMMENTARY_MODE", "all"),
                ):
                    c_a.enqueue_delivery(res)
                    c_b.enqueue_delivery(res)
                    await asyncio.sleep(0.35)
                self.assertEqual(gemini_calls, 1)
                self.assertEqual(c_a.skipped_locked_jobs + c_b.skipped_locked_jobs, 1)
            finally:
                await c_a.stop()
                await c_b.stop()
                await pub.close()
                await mgr.shutdown()
                eng.dispose()
        finally:
            try:
                os.unlink(db_path)
            except OSError:
                pass


class TwoInstanceProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_uvicorn_instances_cross_fanout_rate_limit_and_failover(self):
        redis_server = FakeRespRedisServer()
        redis_server.start()
        tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db_path = tf.name
        tf.close()
        port_a = _free_port()
        port_b = _free_port()
        proc_a = None
        proc_b = None

        try:
            db_url = f"sqlite:///{db_path}"
            eng = create_engine(db_url, connect_args={"check_same_thread": False})

            @event.listens_for(eng, "connect")
            def set_wal(conn, _):
                cur = conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()

            Base.metadata.create_all(bind=eng)
            LocalSession = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

            with LocalSession() as db:
                db.add(
                    Match(
                        id="demo",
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
                fan = User(name="Dist Fan", email="dist_fan@example.com", password_hash=hash_password("FanPass@123"), role=UserRole.FAN)
                adm = User(name="Dist Admin", email="dist_admin@example.com", password_hash=hash_password("AdminPass@123"), role=UserRole.ADMIN)
                db.add_all([fan, adm])
                db.commit()
            eng.dispose()

            base_env = {
                **os.environ,
                "DATABASE_URL": db_url,
                "SIMULATOR_ENABLED": "true",
                "SIMULATOR_MATCH_ID": "demo",
                "SIMULATOR_INTERVAL_SECONDS": "0.6",
                "REDIS_ENABLED": "true",
                "REDIS_URL": redis_server.url,
                "REDIS_CHANNEL_PREFIX": "p9two",
                "MODERATION_PROVIDER": "groq",
                "GROQ_API_KEY": "",
                "MODERATION_API_KEY": "",
                "GEMINI_API_KEY": "",
            }

            proc_a = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_a), "--log-level", "warning"],
                cwd=str(BACKEND_DIR),
                env=base_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            url_a = f"http://127.0.0.1:{port_a}"
            for _ in range(50):
                if proc_a.poll() is not None:
                    raise RuntimeError(f"Instance A exited prematurely with code {proc_a.returncode}")
                try:
                    st, _, _ = _http_json(url_a, "GET", "/api/realtime/health", timeout=1.5)
                    if st == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.15)

            proc_b = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port_b), "--log-level", "warning"],
                cwd=str(BACKEND_DIR),
                env=base_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            url_b = f"http://127.0.0.1:{port_b}"
            for _ in range(50):
                if proc_b.poll() is not None:
                    raise RuntimeError(f"Instance B exited prematurely with code {proc_b.returncode}")
                try:
                    st, _, _ = _http_json(url_b, "GET", "/api/realtime/health", timeout=1.5)
                    if st == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.15)

            st_ha, ha, _ = _http_json(url_a, "GET", "/api/realtime/health")
            st_hb, hb, _ = _http_json(url_b, "GET", "/api/realtime/health")
            self.assertEqual(st_ha, 200)
            self.assertEqual(st_hb, 200)
            self.assertEqual(ha["mode"], "redis")
            self.assertEqual(hb["mode"], "redis")

            st_lf, lf, _ = _http_json(url_a, "POST", "/api/auth/login", body={"email": "dist_fan@example.com", "password": "FanPass@123"})
            st_la, la, _ = _http_json(url_b, "POST", "/api/auth/login", body={"email": "dist_admin@example.com", "password": "AdminPass@123"})
            self.assertEqual(st_lf, 200)
            self.assertEqual(st_la, 200)
            fan_token = lf["token"]
            admin_token = la["token"]

            # Connect WS clients to BOTH instances simultaneously
            ws_a = await websockets.connect(f"ws://127.0.0.1:{port_a}/ws?matchId=demo&since=0")
            ws_b = await websockets.connect(f"ws://127.0.0.1:{port_b}/ws?matchId=demo&since=0")
            seqs_a: list[int] = []
            seqs_b: list[int] = []

            async def drain_until(ws, target_list: list[int], min_count: int):
                end = time.monotonic() + 8.0
                while time.monotonic() < end and len(target_list) < min_count:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                    if msg.get("type") == "ball":
                        target_list.append(int(msg["seq"]))

            await asyncio.gather(drain_until(ws_a, seqs_a, 3), drain_until(ws_b, seqs_b, 3))
            self.assertEqual(seqs_a[:3], sorted(seqs_a[:3]))
            self.assertEqual(seqs_a[:3], seqs_b[:3])

            # Manual admin simulate on Instance B broadcasts to Instance A WS client!
            st_sim, sim_res, _ = _http_json(url_b, "POST", "/api/matches/demo/simulate", token=admin_token)
            self.assertEqual(st_sim, 200)
            manual_seq = int(sim_res["ball"]["seq"])

            end = time.monotonic() + 5.0
            while manual_seq not in seqs_a and time.monotonic() < end:
                msg = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
                if msg.get("type") == "ball":
                    seqs_a.append(int(msg["seq"]))
            self.assertIn(manual_seq, seqs_a)

            # Shared rate limiter on Ask the Match across A + B (10 within 30s -> 200, 11th -> 429 + Retry-After)
            statuses = []
            for idx in range(11):
                target_url = url_a if idx % 2 == 0 else url_b
                st_ask, _, hdrs = _http_json(
                    target_url,
                    "POST",
                    "/api/matches/demo/ask",
                    token=fan_token,
                    body={"question": "What is the weather at the stadium?"},
                )
                statuses.append((st_ask, hdrs.get("retry-after")))
            # First 10 within ASK_RATE_LIMIT_MAX_ATTEMPTS=10 succeed (fallback HTTP 200), 11th hits 429
            self.assertEqual(sum(1 for s, _ in statuses if s == 200), 10)
            self.assertEqual(statuses[10][0], 429)
            self.assertTrue(statuses[10][1] is not None)

            await ws_a.close()

            # Simulator failover: gracefully stop Instance A -> Instance B takes over lease seamlessly without resetting seq!
            proc_a.terminate()
            proc_a.wait(timeout=6)
            proc_a = None

            seq_before_failover = max(seqs_b) if seqs_b else manual_seq
            failover_seqs: list[int] = []
            end = time.monotonic() + 14.0
            while time.monotonic() < end and len(failover_seqs) < 2:
                msg = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=5.0))
                if msg.get("type") == "ball" and int(msg["seq"]) > seq_before_failover:
                    failover_seqs.append(int(msg["seq"]))

            self.assertEqual(len(failover_seqs), 2)
            self.assertTrue(all(s > seq_before_failover for s in failover_seqs))
            await ws_b.close()

        finally:
            for p in (proc_a, proc_b):
                if p is not None and p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        p.kill()
            redis_server.stop()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(db_path + suffix)
                except OSError:
                    pass
