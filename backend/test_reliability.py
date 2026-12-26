import asyncio
import http.client
import json
import os
import socket
import tempfile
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
from app.models import Match, User, UserRole
from app.realtime import ConnectionManager, InMemoryEventPublisher
from app.seed import seed_demo_match
from app.simulation import DeliveryOutcome, generate_next_delivery


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _BufferFakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    """Reliability tests for restarts, abrupt disconnects, chunked replay, and cycles."""

    async def test_publisher_buffer_cap_prevents_unbounded_growth(self):
        manager = ConnectionManager(max_queue_size=64, send_timeout_seconds=1.0)
        publisher = InMemoryEventPublisher(
            manager,
            reorder_flush_delay_seconds=5.0,
            max_pending_per_match=16,
        )
        ws = _BufferFakeWS()
        sub = await manager.register(ws, "demo", since=0)
        await manager.finalize_replay_handoff(sub, 0, had_replay_events=False)

        await publisher.publish_delivery("demo", {"type": "ball", "seq": 1, "match_id": "demo"})
        # Push seq=3..18 (16 out-of-order items -> triggers immediate bounded cap flush)
        for seq in range(3, 19):
            await publisher.publish_delivery("demo", {"type": "ball", "seq": seq, "match_id": "demo"})

        await asyncio.sleep(0.05)
        self.assertEqual(publisher._pending.get("demo"), None)
        self.assertEqual(len(ws.sent), 17)

        await publisher.close()
        await manager.shutdown()

    async def test_server_restart_persistent_replay_and_chunked_260_balls(self):
        tmp_dir = tempfile.mkdtemp(prefix="krikbuzz_restart_")
        db_path = os.path.join(tmp_dir, "restart_test.db")
        db_url = f"sqlite:///{db_path}"

        def make_engine_and_session():
            eng = create_engine(db_url, connect_args={"check_same_thread": False})

            @event.listens_for(eng, "connect")
            def enable_fks(dbapi_conn, _rec):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

            return eng, sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)

        eng1, sl1 = make_engine_and_session()
        Base.metadata.create_all(bind=eng1)
        with sl1() as db:
            seed_demo_match(db)
            for _ in range(260):
                generate_next_delivery(db, match_id="demo", outcome=DeliveryOutcome(runs_off_bat=1))
            adm = User(
                name="Restart Admin",
                email="restart_admin@example.com",
                password_hash=hash_password("Admin@12345"),
                role=UserRole.ADMIN,
            )
            db.add(adm)
            db.commit()
            db.refresh(adm)
            token = create_access_token(adm.id)
        eng1.dispose()

        # Simulate brand-new backend process ("Server 2") after restart
        eng2, sl2 = make_engine_and_session()

        def override_get_db():
            db = sl2()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()

        port = _find_free_port()
        with patch("app.main.settings.SIMULATOR_ENABLED", False), patch("app.main.settings.REDIS_ENABLED", False):
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            srv_task = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.05)

            try:
                # 1. Chunked replay of 260 balls (200 + 60) + post-restart live seq=261
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since=0") as ws:
                    replayed = [
                        json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                        for _ in range(260)
                    ]
                    self.assertEqual([b["seq"] for b in replayed], list(range(1, 261)))

                    def sim_one():
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request(
                            "POST",
                            "/api/matches/demo/simulate",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        resp = conn.getresponse()
                        resp.read()
                        conn.close()
                        return resp.status

                    st = await asyncio.to_thread(sim_one)
                    self.assertEqual(st, 200)
                    live_ball = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    self.assertEqual(live_ball["seq"], 261)
                    self.assertIn("committed_at", live_ball)

                # 2. Sudden abrupt socket close cleanup check (abort TCP without close frame)
                ws_abrupt = await websockets.connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since=261")
                await asyncio.sleep(0.05)
                self.assertEqual(await connection_manager.active_connection_count("demo"), 1)
                ws_abrupt.transport.abort()
                await asyncio.sleep(0.15)
                self.assertEqual(await connection_manager.active_connection_count("demo"), 0)
            finally:
                server.should_exit = True
                await asyncio.wait_for(srv_task, timeout=5.0)
                app.dependency_overrides.clear()
                eng2.dispose()
                try:
                    os.remove(db_path)
                    os.rmdir(tmp_dir)
                except OSError:
                    pass

    async def test_innings_and_match_cycle_transitions_over_websocket(self):
        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        SL = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        def override_get_db():
            db = SL()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        event_publisher._last_published_seq.clear()
        event_publisher._pending.clear()

        with SL() as db:
            demo, _ = seed_demo_match(db)
            # Fast-forward Innings 1 to 9 wickets & 6 runs (1 six + 9 wickets = 10 balls)
            for i in range(10):
                outcome = (
                    DeliveryOutcome(runs_off_bat=6)
                    if i == 0
                    else DeliveryOutcome(is_wicket=True, wicket_type="bowled")
                )
                generate_next_delivery(db, match_id="demo", outcome=outcome)
            adm = User(
                name="Cycle Admin",
                email="cycle_adm@example.com",
                password_hash=hash_password("Admin@12345"),
                role=UserRole.ADMIN,
            )
            db.add(adm)
            db.commit()
            db.refresh(adm)
            token = create_access_token(adm.id)

        port = _find_free_port()
        with patch("app.main.settings.SIMULATOR_ENABLED", False), patch("app.main.settings.REDIS_ENABLED", False):
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            srv_task = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.05)

            try:
                async with websockets.connect(f"ws://127.0.0.1:{port}/ws?matchId=demo&since=10") as ws:
                    # 10th wicket ends Innings 1; then drive Innings 2 to completion -> cycle 2
                    def drive_ball(outcome):
                        with SL() as db:
                            res = generate_next_delivery(db, match_id="demo", outcome=outcome)
                            return res

                    # Ball 11: 10th wicket of innings 1
                    r11 = await asyncio.to_thread(drive_ball, DeliveryOutcome(is_wicket=True, wicket_type="caught"))
                    from app.schemas.match import serialize_ws_ball_event
                    await event_publisher.publish_delivery(
                        "demo",
                        serialize_ws_ball_event(r11.ball, match=r11.match, committed_at=r11.committed_at),
                    )
                    ev11 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    self.assertEqual(ev11["seq"], 11)
                    self.assertEqual(ev11["innings"], 1)
                    self.assertEqual(ev11["score_wickets"], 10)
                    self.assertEqual(ev11["match"]["current_innings"], 2)
                    self.assertEqual(ev11["match"]["target_score"], 7)

                    # Balls 12 & 13: chase 7 runs (6 + 1) -> COMPLETED
                    for outcome in (DeliveryOutcome(runs_off_bat=6), DeliveryOutcome(runs_off_bat=1)):
                        res = await asyncio.to_thread(drive_ball, outcome)
                        await event_publisher.publish_delivery(
                            "demo",
                            serialize_ws_ball_event(res.ball, match=res.match, committed_at=res.committed_at),
                        )
                    ev12 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    ev13 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    self.assertEqual(ev13["seq"], 13)
                    self.assertEqual(ev13["match"]["status"], "completed")

                    # Ball 14 via admin endpoint starts match_cycle_id=2 with seq=14
                    def post_sim():
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn.request(
                            "POST",
                            "/api/matches/demo/simulate",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        r = conn.getresponse()
                        r.read()
                        conn.close()
                        return r.status

                    self.assertEqual(await asyncio.to_thread(post_sim), 200)
                    ev14 = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    self.assertEqual(ev14["seq"], 14)
                    self.assertEqual(ev14["match_cycle_id"], 2)
                    self.assertEqual(ev14["innings"], 1)
            finally:
                server.should_exit = True
                await asyncio.wait_for(srv_task, timeout=5.0)
                app.dependency_overrides.clear()
                Base.metadata.drop_all(bind=engine)
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
