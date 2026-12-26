import asyncio
import http.client
import json
import socket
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
from app.main import app, connection_manager, event_publisher
from app.models import Match, MatchStatus, User, UserRole
from app.realtime import ConnectionManager, InMemoryEventPublisher
from app.schemas.match import serialize_ws_ball_event
from app.seed import seed_demo_match
from app.simulation import (
    DeliveryOutcome,
    DemoMatchSimulator,
    generate_next_delivery,
)
from test_auth import call_asgi


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeWebSocket:
    """Minimal WebSocket double for isolated ConnectionManager unit tests."""

    def __init__(self, send_delay: float = 0.0, fail_on_send: bool = False) -> None:
        self.send_delay = send_delay
        self.fail_on_send = fail_on_send
        self.sent: list[dict] = []
        self.closed_codes: list[tuple[int, str]] = []

    async def send_json(self, payload: dict) -> None:
        if self.send_delay > 0:
            await asyncio.sleep(self.send_delay)
        if self.fail_on_send:
            raise RuntimeError("socket write failed")
        self.sent.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_codes.append((code, reason))


class RealtimeHubUnitTests(unittest.IsolatedAsyncioTestCase):
    """Unit tests for ConnectionManager backpressure, ordering, replay handoff, and shutdown."""

    async def test_slow_client_isolation_and_graceful_shutdown(self):
        manager = ConnectionManager(
            max_queue_size=2,
            send_timeout_seconds=0.15,
            heartbeat_seconds=10.0,
        )
        fast_ws = _FakeWebSocket(send_delay=0.0)
        slow_ws = _FakeWebSocket(send_delay=0.5)

        fast_sub = await manager.register(fast_ws, "demo", since=0)
        slow_sub = await manager.register(slow_ws, "demo", since=0)
        other_ws = _FakeWebSocket(send_delay=0.0)
        other_sub = await manager.register(other_ws, "other_match", since=0)

        await manager.stream_replay_and_handoff(fast_sub, [])
        await manager.stream_replay_and_handoff(slow_sub, [])
        await manager.stream_replay_and_handoff(other_sub, [])

        for seq in range(1, 6):
            await manager.broadcast("demo", {"type": "ball", "seq": seq, "match_id": "demo"})
            await asyncio.sleep(0.02)

        # Wait long enough for slow_ws send_timeout (0.15s) to trigger
        await asyncio.sleep(0.25)

        # Fast client on 'demo' received all 5 balls; 'other_match' received 0
        self.assertEqual([item["seq"] for item in fast_ws.sent], [1, 2, 3, 4, 5])
        self.assertEqual(other_ws.sent, [])

        # Slow client was isolated and disconnected safely
        self.assertTrue(slow_sub.closed)
        self.assertTrue(any(code == 1008 for code, _ in slow_ws.closed_codes))
        self.assertEqual(await manager.active_connection_count("demo"), 1)

        await manager.shutdown()
        self.assertEqual(await manager.active_connection_count(), 0)
        self.assertTrue(any(code == 1001 for code, _ in fast_ws.closed_codes))
        self.assertTrue(any(code == 1001 for code, _ in other_ws.closed_codes))

    async def test_replay_to_live_handoff_no_gaps_no_duplicates(self):
        manager = ConnectionManager(max_queue_size=16, send_timeout_seconds=1.0)
        ws = _FakeWebSocket()
        sub = await manager.register(ws, "demo", since=1)

        # Simulate live balls seq=4 and seq=5 committed DURING historical DB replay (seq=2, seq=3)
        await manager.broadcast("demo", {"type": "ball", "seq": 5, "match_id": "demo"})
        await manager.broadcast("demo", {"type": "ball", "seq": 4, "match_id": "demo"})
        # Duplicate seq=3 overlapping DB replay should also be deduplicated
        await manager.broadcast("demo", {"type": "ball", "seq": 3, "match_id": "demo"})

        replay = [
            {"type": "ball", "seq": 2, "match_id": "demo"},
            {"type": "ball", "seq": 3, "match_id": "demo"},
        ]
        ok = await manager.stream_replay_and_handoff(sub, replay)
        self.assertTrue(ok)

        # Live ball after handoff
        await manager.broadcast("demo", {"type": "ball", "seq": 6, "match_id": "demo"})
        await asyncio.sleep(0.05)

        self.assertEqual([item["seq"] for item in ws.sent], [2, 3, 4, 5, 6])
        await manager.shutdown()

    async def test_publisher_reorders_out_of_order_concurrent_commits(self):
        manager = ConnectionManager(max_queue_size=16, send_timeout_seconds=1.0)
        publisher = InMemoryEventPublisher(manager, reorder_flush_delay_seconds=0.1)
        ws = _FakeWebSocket()
        sub = await manager.register(ws, "demo", since=0)
        await manager.stream_replay_and_handoff(sub, [])

        # Establish seq=1, then simulate concurrent threads committing 3 before 2
        await publisher.publish_delivery("demo", {"type": "ball", "seq": 1, "match_id": "demo"})
        await publisher.publish_delivery("demo", {"type": "ball", "seq": 3, "match_id": "demo"})
        await publisher.publish_delivery("demo", {"type": "ball", "seq": 2, "match_id": "demo"})
        await asyncio.sleep(0.05)

        self.assertEqual([item["seq"] for item in ws.sent], [1, 2, 3])
        await publisher.close()
        await manager.shutdown()

    async def test_delayed_lower_seq_beyond_flush_delay_recovers_via_db(self):
        manager = ConnectionManager(max_queue_size=16, send_timeout_seconds=1.0)
        db_rows = [
            {"type": "ball", "seq": 1, "match_id": "demo"},
            {"type": "ball", "seq": 2, "match_id": "demo"},
            {"type": "ball", "seq": 3, "match_id": "demo"},
        ]

        def fake_replay_fetcher(match_id: str, since_seq: int) -> list[dict]:
            return [row for row in db_rows if row["match_id"] == match_id and row["seq"] > since_seq]

        publisher = InMemoryEventPublisher(
            manager,
            reorder_flush_delay_seconds=0.05,
            replay_fetcher=fake_replay_fetcher,
        )
        ws = _FakeWebSocket()
        sub = await manager.register(ws, "demo", since=0)
        await manager.stream_replay_and_handoff(sub, [])

        await publisher.publish_delivery("demo", db_rows[0])
        # Higher seq=3 arrives first while seq=2 thread is delayed past 50ms flush window
        await publisher.publish_delivery("demo", db_rows[2])
        await asyncio.sleep(0.12)
        # Delayed thread now publishes seq=2 -> must be deduplicated cleanly without gap
        await publisher.publish_delivery("demo", db_rows[1])
        await asyncio.sleep(0.05)

        self.assertEqual([item["seq"] for item in ws.sent], [1, 2, 3])
        await publisher.close()
        await manager.shutdown()

    async def test_replay_handoff_recovers_gap_in_replay_buffer(self):
        manager = ConnectionManager(max_queue_size=16, send_timeout_seconds=1.0)
        ws = _FakeWebSocket()
        sub = await manager.register(ws, "demo", since=0)

        # Replay buffer missed seq=3 and captured seq=4; gap_fetcher recovers seq=3
        await manager.broadcast("demo", {"type": "ball", "seq": 4, "match_id": "demo"})

        def gap_fetcher(_match_id: str, since_seq: int) -> list[dict]:
            all_events = [
                {"type": "ball", "seq": 2, "match_id": "demo"},
                {"type": "ball", "seq": 3, "match_id": "demo"},
                {"type": "ball", "seq": 4, "match_id": "demo"},
            ]
            return [e for e in all_events if e["seq"] > since_seq]

        ok = await manager.stream_replay_and_handoff(
            sub,
            [{"type": "ball", "seq": 2, "match_id": "demo"}],
            gap_fetcher=gap_fetcher,
        )
        self.assertTrue(ok)
        await asyncio.sleep(0.05)

        self.assertEqual([item["seq"] for item in ws.sent], [2, 3, 4])
        await manager.shutdown()


class LiveWebSocketServerTests(unittest.IsolatedAsyncioTestCase):
    """Real TCP Uvicorn + websockets integration tests on an isolated SQLite DB."""

    async def asyncSetUp(self):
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

        def override_get_db():
            db = self.SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db

        with self.SessionLocal() as db:
            seed_demo_match(db)
            db.add(
                Match(
                    id="other_match",
                    team_a_name="Metro Lions",
                    team_a_short="MTL",
                    team_b_name="Valley Hawks",
                    team_b_short="VLH",
                    status=MatchStatus.UPCOMING,
                    current_innings=1,
                    batting_team="MTL",
                    bowling_team="VLH",
                )
            )
            admin = User(
                name="WS Admin",
                email="ws_admin@example.com",
                password_hash=hash_password("AdminPass@123"),
                role=UserRole.ADMIN,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
            self.admin_token = create_access_token(admin.id)

        # Reset publisher watermark between test methods
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()

        self.port = _find_free_port()
        self.ws_base = f"ws://127.0.0.1:{self.port}/ws"

        # Disable auto-simulator and Redis inside lifespan for isolated single-instance tests
        self.redis_patch = patch("app.main.settings.REDIS_ENABLED", False)
        self.redis_patch.start()
        self.sim_patch = patch("app.main.settings.SIMULATOR_ENABLED", False)
        self.sim_patch.start()

        config = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
        )
        self.server = uvicorn.Server(config)
        self.server_task = asyncio.create_task(self.server.serve())

        for _ in range(50):
            if self.server.started:
                break
            await asyncio.sleep(0.05)
        self.assertTrue(self.server.started, "Test Uvicorn server did not start in time")

    async def asyncTearDown(self):
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.server_task, timeout=5.0)
        except TimeoutError:
            self.server_task.cancel()
        self.sim_patch.stop()
        self.redis_patch.stop()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=self.engine)
        self.engine.dispose()

    def _http_simulate(self, match_id: str = "demo") -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(
                "POST",
                f"/api/matches/{match_id}/simulate",
                headers={"Authorization": f"Bearer {self.admin_token}"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
        finally:
            conn.close()

    async def test_validation_and_unknown_match_close_gracefully(self):
        async with websockets.connect(f"{self.ws_base}?matchId=unknown&since=0") as ws:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
            self.assertEqual(msg["type"], "error")
            self.assertEqual(msg["detail"], "Match not found")
            with self.assertRaises(websockets.exceptions.ConnectionClosed) as ctx:
                await asyncio.wait_for(ws.recv(), timeout=3.0)
            self.assertEqual(ctx.exception.rcvd.code, 1008)

        for bad_since in ("-1", "abc", "\u0661"):
            async with websockets.connect(f"{self.ws_base}?matchId=demo&since={bad_since}") as ws:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                self.assertEqual(msg["type"], "error")
                self.assertEqual(msg["detail"], "Invalid since parameter")
                with self.assertRaises(websockets.exceptions.ConnectionClosed) as ctx:
                    await asyncio.wait_for(ws.recv(), timeout=3.0)
                self.assertEqual(ctx.exception.rcvd.code, 1008)

    async def test_replay_multi_client_broadcast_match_isolation_and_reconnect(self):
        # Pre-seed 11 balls (completing innings 1 via 10 wickets -> Match transitions to innings 2)
        with self.SessionLocal() as db:
            for idx in range(11):
                outcome = (
                    DeliveryOutcome(runs_off_bat=4)
                    if idx == 0
                    else DeliveryOutcome(is_wicket=True, wicket_type="bowled")
                )
                generate_next_delivery(db, match_id="demo", outcome=outcome)

        # Client A connects with since=8 (misses seq 9, 10, 11); Client B connects to demo since=11;
        # Client C connects to other_match since=0
        async with (
            websockets.connect(f"{self.ws_base}?matchId=demo&since=8") as ws_a,
            websockets.connect(f"{self.ws_base}?matchId=demo&since=11") as ws_b,
            websockets.connect(f"{self.ws_base}?matchId=other_match&since=0") as ws_other,
        ):
            replayed_a = [
                json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
                for _ in range(3)
            ]
            self.assertEqual([m["seq"] for m in replayed_a], [9, 10, 11])
            for m in replayed_a:
                self.assertEqual(m["type"], "ball")
                self.assertNotIn("match", m)  # Historical replay preserves original snapshot

            # Final ball of innings 1 (seq=11) retains innings 1 scoreboard snapshot (4/10)
            self.assertEqual(replayed_a[-1]["innings"], 1)
            self.assertEqual(replayed_a[-1]["score_runs"], 4)
            self.assertEqual(replayed_a[-1]["score_wickets"], 10)

            # Trigger admin manual simulation and measure broadcast latency
            t_start = time.perf_counter()
            status_code, rest_payload = await asyncio.to_thread(self._http_simulate, "demo")
            self.assertEqual(status_code, 200)
            expected_seq = rest_payload["ball"]["seq"]
            self.assertEqual(expected_seq, 12)

            live_a = json.loads(await asyncio.wait_for(ws_a.recv(), timeout=3.0))
            live_b = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=3.0))
            latency_ms = (time.perf_counter() - t_start) * 1000.0
            self.assertLess(latency_ms, 1000.0)

            self.assertEqual(live_a["type"], "ball")
            self.assertEqual(live_a["seq"], 12)
            self.assertEqual(live_b["seq"], 12)
            self.assertEqual(live_a["match"]["latest_seq"], 12)

            # other_match client must NOT receive demo broadcasts
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws_other.recv(), timeout=0.2)

        # Verify cleanup after clients disconnect
        await asyncio.sleep(0.05)
        self.assertEqual(await connection_manager.active_connection_count(), 0)

        # Simulate another ball while disconnected, then reconnect since=12 -> receives seq=13
        status_code2, _ = await asyncio.to_thread(self._http_simulate, "demo")
        self.assertEqual(status_code2, 200)
        async with websockets.connect(f"{self.ws_base}?matchId=demo&since=12") as ws_reconnect:
            missed = json.loads(await asyncio.wait_for(ws_reconnect.recv(), timeout=3.0))
            self.assertEqual(missed["seq"], 13)
            self.assertEqual(missed["type"], "ball")

    async def test_auto_simulator_broadcast_and_rollback_does_not_broadcast(self):
        # Verify failed/rolled-back delivery does not broadcast
        async with websockets.connect(f"{self.ws_base}?matchId=demo&since=0") as ws:
            with self.SessionLocal() as db:
                with patch.object(db, "commit", side_effect=RuntimeError("db fail")):
                    with self.assertRaises(RuntimeError):
                        generate_next_delivery(db, match_id="demo")

            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.recv(), timeout=0.2)

            # Start automatic DemoMatchSimulator wired to event_publisher
            simulator = DemoMatchSimulator(
                session_factory=self.SessionLocal,
                engine=self.engine,
                interval_seconds=0.2,
                publisher=event_publisher,
            )
            await simulator.start()
            try:
                received = [
                    json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    for _ in range(3)
                ]
            finally:
                await simulator.stop(timeout_seconds=3.0)

            self.assertEqual([m["seq"] for m in received], [1, 2, 3])
            self.assertTrue(all(m["type"] == "ball" for m in received))

    async def test_delivery_committed_during_replay_on_real_ws(self):
        # Pre-seed seq 1 and 2
        with self.SessionLocal() as db:
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))
            generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=4))

        import app.routers.ws as ws_module
        original_loader = ws_module._load_match_and_replay_sync

        def delayed_loader(*args, **kwargs):
            time.sleep(0.25)
            return original_loader(*args, **kwargs)

        with patch.object(ws_module, "_load_match_and_replay_sync", side_effect=delayed_loader):
            async def commit_live_during_replay():
                await asyncio.sleep(0.1)
                return await asyncio.to_thread(self._http_simulate, "demo")

            live_task = asyncio.create_task(commit_live_during_replay())
            async with websockets.connect(f"{self.ws_base}?matchId=demo&since=0") as ws:
                status_code, _ = await live_task
                self.assertEqual(status_code, 200)

                events = [
                    json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    for _ in range(3)
                ]
                self.assertEqual([e["seq"] for e in events], [1, 2, 3])
                # Ensure no duplicate seq=3 arrives
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(ws.recv(), timeout=0.2)


if __name__ == "__main__":
    unittest.main()
