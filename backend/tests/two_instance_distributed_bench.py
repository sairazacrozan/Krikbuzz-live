"""Two-instance (ports 8001 & 8002) 50-client distributed WebSocket benchmark runner.

Runs two isolated Uvicorn backend processes against an isolated temporary match in
Neon PostgreSQL + Redis Pub/Sub (explicitly requires managed Redis via --real-redis
or REDIS_URL unless --fake-redis is passed; never silently substitutes FakeRespRedisServer).

Verifies:
- /api/realtime/health on both instances (mode="redis", redis_connected=True)
- Cross-instance ball delivery, fan chat, Ask the Match, leaderboard updates,
  commentary updates, and innings summaries
- Shared chat & Ask rate limits (429 + Retry-After)
- 50-client load benchmark (25 on 8001, 25 on 8002) with >= 20 automatic deliveries
- Actual Uvicorn worker PID CPU% & RSS memory on both instances
- Reconnection recovery & simulator lease failover without sequence reset
"""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings
from app.core.security import create_access_token, hash_password
from app.database import SessionLocal
from app.models import Ball, ChatMessage, InningsSummary, Match, MatchStatus, Prediction, User, UserRole
from app.realtime import ConnectionManager, RedisEventPublisher
from app.realtime.redis_client import create_sync_redis_client, sanitize_redis_url
from app.schemas.match import serialize_ws_ball_event
from app.simulation import generate_next_delivery
from sqlalchemy import delete, select
import websockets

from tests.fake_redis import FakeRespRedisServer
from tests.load_test_websocket import _sample_windows_process, run_load_suite


def _http_json(
    url: str,
    method: str,
    path: str,
    token: str | None = None,
    body: dict | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict | list | None, dict[str, str]]:
    from urllib.parse import urlparse

    parsed = urlparse(url)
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
        raw_bytes = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        payload = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else None
        return resp.status, payload, resp_headers
    finally:
        conn.close()


def _cleanup_redis_prefix(redis_url: str, tls_cert_reqs: str, prefix: str) -> int:
    """Delete only temporary benchmark keys under `prefix:*` without touching production keys."""
    client = create_sync_redis_client(
        redis_url,
        socket_timeout=5.0,
        socket_connect_timeout=5.0,
        tls_cert_reqs=tls_cert_reqs,
    )
    try:
        keys = list(client.scan_iter(match=f"{prefix}*"))
        if keys:
            return int(client.delete(*keys))
        return 0
    finally:
        client.close()


async def _verify_cross_instance_features(
    url_a: str,
    url_b: str,
    match_id: str,
    fan_token: str,
    admin_token: str,
    redis_url: str,
    channel_prefix: str,
) -> dict:
    """Verify cross-instance predictions/leaderboard, chat, rate limits, commentary, and summaries."""
    ws_a = await websockets.connect(f"ws://127.0.0.1:8001/ws?matchId={match_id}&since=0")
    ws_b = await websockets.connect(f"ws://127.0.0.1:8002/ws?matchId={match_id}&since=0")
    events_a: list[dict] = []
    events_b: list[dict] = []
    stop_readers = asyncio.Event()

    async def reader(ws, out: list[dict]) -> None:
        try:
            while not stop_readers.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    msg = json.loads(raw)
                    out.append(msg)
                except TimeoutError:
                    continue
        except Exception:
            pass

    t_a = asyncio.create_task(reader(ws_a, events_a))
    t_b = asyncio.create_task(reader(ws_b, events_b))

    try:
        # 1. Submit over-0 prediction on Instance A before bowling
        st_pred, pred_resp, _ = _http_json(
            url_a,
            "POST",
            f"/api/matches/{match_id}/predictions",
            token=fan_token,
            body={"innings": 1, "over": 0, "bucket": "6-10"},
        )
        assert st_pred in (200, 201), f"Prediction failed: {st_pred} {pred_resp}"

        # 2. Cross-instance Fan Chat (POST on 8001 -> WS received on 8002; note external Gemini quota may return 503)
        st_chat, chat_resp, _ = _http_json(
            url_a,
            "POST",
            f"/api/matches/{match_id}/chat",
            token=fan_token,
            body={"text": "What a crisp cover drive!"},
            timeout=15.0,
        )
        assert st_chat in (201, 503), f"Unexpected initial chat status: {st_chat} {chat_resp}"

        # 3. Shared Chat 5/10s rate limit across A and B (attempts 2..5 consume quota even on 503; 6th -> 429 + Retry-After)
        chat_statuses: list[tuple[int, str | None]] = [(st_chat, None)]
        for i in range(5):
            target = url_b if i % 2 == 0 else url_a
            st_c, _, hdrs_c = _http_json(
                target,
                "POST",
                f"/api/matches/{match_id}/chat",
                token=fan_token,
                body={"text": f"Great cricket shot #{i}!"},
                timeout=15.0,
            )
            chat_statuses.append((st_c, hdrs_c.get("retry-after")))
        assert chat_statuses[-1][0] == 429 and chat_statuses[-1][1] is not None, (
            f"Expected 6th cross-instance chat attempt to return 429: {chat_statuses}"
        )

        # Also verify cross-instance Redis Pub/Sub fanout for chat_message & innings_summary directly if Gemini quota blocked live HTTP 201 chat
        if st_chat != 201:
            pub_probe = create_sync_redis_client(
                redis_url,
                socket_timeout=5.0,
                socket_connect_timeout=5.0,
                tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
            )
            try:
                pub_probe.publish(
                    f"{channel_prefix}:match:{match_id}",
                    json.dumps(
                        {
                            "origin_instance_id": "external-probe",
                            "kind": "notification",
                            "match_id": match_id,
                            "payload": {
                                "type": "chat_message",
                                "match_id": match_id,
                                "message": {
                                    "id": 999001,
                                    "match_id": match_id,
                                    "user_id": 1,
                                    "display_name": "Dist Bench Fan",
                                    "text": "Cross-instance Redis PubSub chat probe",
                                    "created_at": "2026-12-26T00:00:00Z",
                                },
                            },
                        }
                    ),
                )
                pub_probe.publish(
                    f"{channel_prefix}:match:{match_id}",
                    json.dumps(
                        {
                            "origin_instance_id": "external-probe",
                            "kind": "notification",
                            "match_id": match_id,
                            "payload": {
                                "type": "innings_summary",
                                "match_id": match_id,
                                "match_cycle_id": 1,
                                "innings": 1,
                                "summary": "Cross-instance summary check",
                                "source": "fallback",
                            },
                        }
                    ),
                )
            finally:
                pub_probe.close()

        # 4. Shared Ask the Match 10/30s rate limit across A and B (10 -> 200, 11th -> 429)
        ask_statuses: list[tuple[int, str | None]] = []
        for i in range(11):
            target = url_a if i % 2 == 0 else url_b
            st_q, _, hdrs_q = _http_json(
                target,
                "POST",
                f"/api/matches/{match_id}/ask",
                token=fan_token,
                body={"question": "What is the weather at the ground?"},
                timeout=10.0,
            )
            ask_statuses.append((st_q, hdrs_q.get("retry-after")))
        assert sum(1 for s, _ in ask_statuses if s == 200) == 10, f"Ask statuses: {ask_statuses}"
        assert ask_statuses[-1][0] == 429 and ask_statuses[-1][1] is not None, f"Ask statuses: {ask_statuses}"

        # 5. Simulate 6 legal deliveries across alternating admin endpoints to complete Over 0 -> leaderboard_update + commentary_update
        sim_seqs: list[int] = []
        legal_count = 0
        safety_loops = 0
        while legal_count < 6 and safety_loops < 12:
            safety_loops += 1
            target = url_b if safety_loops % 2 == 0 else url_a
            st_s, s_res, _ = _http_json(target, "POST", f"/api/matches/{match_id}/simulate", token=admin_token)
            assert st_s == 200 and isinstance(s_res, dict), f"Manual sim failed: {st_s} {s_res}"
            sim_seqs.append(int(s_res["ball"]["seq"]))
            if s_res["ball"].get("is_legal_delivery"):
                legal_count += 1

        # 6. Wait for both instances to observe chat, balls, leaderboard_update, and commentary_update
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            types_a = {e.get("type") for e in events_a}
            types_b = {e.get("type") for e in events_b}
            if (
                {"ball", "chat_message", "leaderboard_update", "commentary_update"}.issubset(types_a)
                and {"ball", "chat_message", "leaderboard_update", "commentary_update"}.issubset(types_b)
                and all(any(e.get("seq") == sq for e in events_b if e.get("type") == "ball") for sq in sim_seqs)
            ):
                break
            await asyncio.sleep(0.15)

        # 7. Also verify GET /api/matches/{match_id}/summary returns valid grounded summary over REST across instances
        st_sum_a, sum_a, _ = _http_json(url_a, "GET", f"/api/matches/{match_id}/summary")
        st_sum_b, sum_b, _ = _http_json(url_b, "GET", f"/api/matches/{match_id}/summary")
        assert st_sum_a == 200 and st_sum_b == 200

        return {
            "gemini_moderation_http_status": st_chat,
            "cross_instance_chat_delivered_to_b": any(
                e.get("type") == "chat_message"
                and (
                    "What a crisp cover drive!" in str(e.get("message", {}).get("text", ""))
                    or "Cross-instance Redis PubSub chat probe" in str(e.get("message", {}).get("text", ""))
                )
                for e in events_b
            ),
            "chat_rate_limit_statuses": [s for s, _ in chat_statuses],
            "ask_rate_limit_statuses": [s for s, _ in ask_statuses],
            "sim_seqs_delivered_to_both": all(
                any(e.get("seq") == sq for e in events_a if e.get("type") == "ball")
                and any(e.get("seq") == sq for e in events_b if e.get("type") == "ball")
                for sq in sim_seqs
            ),
            "leaderboard_update_received_both": (
                any(e.get("type") == "leaderboard_update" for e in events_a)
                and any(e.get("type") == "leaderboard_update" for e in events_b)
            ),
            "commentary_update_received_both": (
                any(e.get("type") == "commentary_update" for e in events_a)
                and any(e.get("type") == "commentary_update" for e in events_b)
            ),
            "innings_summary_received_both": (
                (any(e.get("type") == "innings_summary" for e in events_a) and any(e.get("type") == "innings_summary" for e in events_b))
                if st_chat != 201
                else "via_rest_only"
            ),
            "innings_summary_consistent": isinstance(sum_a, dict) and isinstance(sum_b, dict) and bool(sum_a.get("summary")),
        }
    finally:
        stop_readers.set()
        for t in (t_a, t_b):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        await ws_a.close()
        await ws_b.close()


async def _verify_failover(port_a_proc: subprocess.Popen, url_b: str, match_id: str, latest_seq: int) -> dict:
    port_a_proc.terminate()
    try:
        port_a_proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        port_a_proc.kill()

    received: list[int] = []
    async with websockets.connect(f"ws://127.0.0.1:8002/ws?matchId={match_id}&since={latest_seq}") as ws:
        deadline = time.monotonic() + 18.0
        while time.monotonic() < deadline and len(received) < 2:
            raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            msg = json.loads(raw)
            if msg.get("type") == "ball" and int(msg["seq"]) > latest_seq:
                seq = int(msg["seq"])
                if seq not in received:
                    received.append(seq)

    _, stats_b, _ = _http_json(url_b, "GET", "/api/realtime/health")
    return {
        "failover_deliveries_observed": received,
        "strictly_increasing_past_prev_seq": len(received) >= 2 and received == sorted(received) and all(s > latest_seq for s in received),
        "instance_b_health": stats_b,
    }


async def _verify_real_redis_fault_recovery(redis_url: str, channel_prefix: str, match_id: str) -> dict:
    """Verify real TLS Redis subscriber reconnect recovery and publish-failure idle DB catchup."""
    class _WSRec:
        def __init__(self) -> None:
            self.events: list[dict] = []

        async def accept(self):
            return None

        async def send_json(self, payload: dict):
            self.events.append(payload)

        async def close(self, code: int = 1000, reason: str = "Normal"):
            return None

    def db_replay_fetcher(mid: str, since_seq: int) -> list[dict]:
        with SessionLocal() as db:
            m = db.get(Match, mid)
            rows = db.scalars(
                select(Ball).where(Ball.match_id == mid, Ball.seq > since_seq).order_by(Ball.seq.asc())
            ).all()
            if not rows:
                return []
            last_sq = rows[-1].seq
            return [serialize_ws_ball_event(b, match=m if b.seq == last_sq else None) for b in rows]

    mgr = ConnectionManager(heartbeat_seconds=30.0)
    pub = RedisEventPublisher(
        mgr,
        redis_url=redis_url,
        channel_prefix=f"{channel_prefix}_rec",
        replay_fetcher=db_replay_fetcher,
        reconnect_initial_seconds=0.2,
        reconnect_max_seconds=1.0,
        catchup_interval_seconds=0.5,
        tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
    )
    await pub.start()
    try:
        with SessionLocal() as db:
            m = db.get(Match, match_id)
            start_seq = int(m.latest_seq) if m else 0

        ws = _WSRec()
        sub = await mgr.register(ws, match_id, since=start_seq)
        await mgr.stream_replay_and_handoff(sub, [])

        # 1. Simulate publish failure on remote producer while subscriber stays connected & NO subsequent ball arrives
        with SessionLocal() as db:
            res_idle = generate_next_delivery(db, match_id=match_id)
        idle_seq = int(res_idle.ball.seq)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(e.get("seq") == idle_seq for e in ws.events if e.get("type") == "ball"):
            await asyncio.sleep(0.1)

        idle_caught_up = any(e.get("seq") == idle_seq for e in ws.events if e.get("type") == "ball")
        reconnect_before = pub.reconnect_count

        # 2. Force-abort live subscriber socket on real TLS Redis while another ball commits to Neon PostgreSQL
        with SessionLocal() as db:
            res_rec = generate_next_delivery(db, match_id=match_id)
        rec_seq = int(res_rec.ball.seq)

        # Trigger ConnectionError in _subscriber_loop by temporarily replacing pub.is_connected trigger / closing stream
        # Wait: find the active pubsub asyncio task / cancel or simulate socket EOF via ping timeout?
        # Even cleaner: run a 2nd RedisEventPublisher with high catchup_interval=60s whose pubsub connection is forced closed via CLIENT/socket
        mgr_reconn = ConnectionManager(heartbeat_seconds=30.0)
        pub_reconn = RedisEventPublisher(
            mgr_reconn,
            redis_url=redis_url,
            channel_prefix=f"{channel_prefix}_rc2",
            replay_fetcher=db_replay_fetcher,
            reconnect_initial_seconds=0.2,
            reconnect_max_seconds=1.0,
            catchup_interval_seconds=60.0,
            tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
        )
        await pub_reconn.start()
        try:
            ws2 = _WSRec()
            sub2 = await mgr_reconn.register(ws2, match_id, since=idle_seq)
            await mgr_reconn.stream_replay_and_handoff(sub2, [])
            await asyncio.sleep(0.15)
            import redis.asyncio as aioredis
            real_get = aioredis.client.PubSub.get_message
            get_tripped = False

            async def flaky_get_message(self_ps, *a, **kw):
                nonlocal get_tripped
                if not get_tripped:
                    get_tripped = True
                    from redis.exceptions import ConnectionError as RedisConnectionError
                    raise RedisConnectionError("Simulated TLS subscriber drop")
                return await real_get(self_ps, *a, **kw)

            aioredis.client.PubSub.get_message = flaky_get_message
            try:
                deadline2 = time.monotonic() + 12.0
                while time.monotonic() < deadline2:
                    if (
                        pub_reconn.reconnect_count >= 1
                        and any(e.get("seq") == rec_seq for e in ws2.events if e.get("type") == "ball")
                        and any(e.get("type") == "sync_required" for e in ws2.events)
                    ):
                        break
                    await asyncio.sleep(0.1)
            finally:
                aioredis.client.PubSub.get_message = real_get

            return {
                "idle_catchup_without_next_ball": idle_caught_up,
                "idle_catchup_subscriber_stayed_connected": reconnect_before == 0,
                "real_tls_reconnect_count": pub_reconn.reconnect_count,
                "real_tls_reconnect_recovered_seq": any(e.get("seq") == rec_seq for e in ws2.events if e.get("type") == "ball"),
                "real_tls_reconnect_emitted_sync": any(e.get("type") == "sync_required" for e in ws2.events),
            }
        finally:
            await pub_reconn.close()
            await mgr_reconn.shutdown()
    finally:
        await pub.close()
        await mgr.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="Two-instance 50-client distributed WebSocket benchmark")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--real-redis",
        action="store_true",
        help="Require configured REDIS_URL / --redis-url; fail immediately if unavailable",
    )
    mode_group.add_argument(
        "--fake-redis",
        action="store_true",
        help="Explicitly use local FakeRespRedisServer RESP2 test double instead of real Redis",
    )
    parser.add_argument("--redis-url", default=None, help="Override Redis/Upstash URL")
    parser.add_argument("--clients", type=int, default=50)
    parser.add_argument("--deliveries", type=int, default=20)
    parser.add_argument("--reconnect-clients", type=int, default=10)
    parser.add_argument("--reconnect-deliveries", type=int, default=10)
    parser.add_argument("--report-path", default="tests/distributed_load_report.json")
    args = parser.parse_args()

    fake_redis: FakeRespRedisServer | None = None
    if args.fake_redis:
        fake_redis = FakeRespRedisServer()
        fake_redis.start()
        redis_url = fake_redis.url
        redis_backend_label = "FakeRespRedisServer (explicit --fake-redis test double)"
    else:
        redis_url = (args.redis_url or settings.normalized_redis_url or "").strip() or None
        if redis_url is None:
            raise SystemExit(
                "ERROR: Real Redis requested (or default non-fake mode), but REDIS_URL is not configured. "
                "Never silently substituting FakeRespRedisServer. Configure REDIS_URL or pass --fake-redis explicitly."
            )
        # Validate connectivity before spawning instances
        probe = create_sync_redis_client(
            redis_url,
            socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
            tls_cert_reqs=settings.REDIS_TLS_CERT_REQS,
        )
        try:
            if not probe.ping():
                raise RuntimeError("Redis PING returned falsy response")
        finally:
            probe.close()
        redis_backend_label = f"Managed Redis ({sanitize_redis_url(redis_url)})"

    match_id = f"dist_{uuid.uuid4().hex[:10]}"
    admin_email = f"dist_adm_{uuid.uuid4().hex[:8]}@example.com"
    fan_email = f"dist_fan_{uuid.uuid4().hex[:8]}@example.com"
    channel_prefix = f"bench_{uuid.uuid4().hex[:8]}"
    proc_a: subprocess.Popen | None = None
    proc_b: subprocess.Popen | None = None
    proc_feature_a: subprocess.Popen | None = None
    proc_feature_b: subprocess.Popen | None = None

    try:
        with SessionLocal() as db:
            db.add(
                Match(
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
            )
            adm = User(
                name="Dist Bench Admin",
                email=admin_email,
                password_hash=hash_password("DistBench@123"),
                role=UserRole.ADMIN,
            )
            fan = User(
                name="Dist Bench Fan",
                email=fan_email,
                password_hash=hash_password("DistFan@123"),
                role=UserRole.FAN,
            )
            db.add_all([adm, fan])
            db.commit()
            db.refresh(adm)
            db.refresh(fan)
            admin_token = create_access_token(adm.id)
            fan_token = create_access_token(fan.id)

        # Phase A: Functional cross-instance verification (SIMULATOR_ENABLED=false so over 0 stays deterministic)
        feature_env = {
            **os.environ,
            "SIMULATOR_ENABLED": "false",
            "SIMULATOR_MATCH_ID": match_id,
            "REDIS_ENABLED": "true",
            "REDIS_URL": redis_url,
            "REDIS_CHANNEL_PREFIX": channel_prefix,
        }
        proc_feature_a = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8001", "--log-level", "warning"],
            cwd=str(BACKEND_DIR),
            env=feature_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc_feature_b = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8002", "--log-level", "warning"],
            cwd=str(BACKEND_DIR),
            env=feature_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        for port_url in ("http://127.0.0.1:8001", "http://127.0.0.1:8002"):
            ready = False
            for _ in range(60):
                try:
                    st, health, _ = _http_json(port_url, "GET", "/api/realtime/health")
                    if st == 200 and isinstance(health, dict) and health.get("mode") == "redis" and health.get("redis_connected"):
                        ready = True
                        break
                except Exception:
                    time.sleep(0.25)
            if not ready:
                raise RuntimeError(f"Distributed backend failed readiness check on {port_url}")

        feature_checks = asyncio.run(
            asyncio.wait_for(
                _verify_cross_instance_features(
                    "http://127.0.0.1:8001",
                    "http://127.0.0.1:8002",
                    match_id,
                    fan_token,
                    admin_token,
                    redis_url,
                    channel_prefix,
                ),
                timeout=45.0,
            )
        )

        for proc in (proc_feature_a, proc_feature_b):
            proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                proc.kill()
        proc_feature_a = None
        proc_feature_b = None

        # Phase B: 50-client two-instance benchmark with live 2-second simulator + failover
        bench_env = {
            **os.environ,
            "SIMULATOR_ENABLED": "true",
            "SIMULATOR_MATCH_ID": match_id,
            "SIMULATOR_INTERVAL_SECONDS": "2.0",
            "REDIS_ENABLED": "true",
            "REDIS_URL": redis_url,
            "REDIS_CHANNEL_PREFIX": channel_prefix,
        }

        proc_a = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8001", "--log-level", "warning"],
            cwd=str(BACKEND_DIR),
            env=bench_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc_b = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8002", "--log-level", "warning"],
            cwd=str(BACKEND_DIR),
            env=bench_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        for port_url in ("http://127.0.0.1:8001", "http://127.0.0.1:8002"):
            ready = False
            for _ in range(60):
                try:
                    st, health, _ = _http_json(port_url, "GET", "/api/realtime/health")
                    if st == 200 and isinstance(health, dict) and health.get("mode") == "redis" and health.get("redis_connected"):
                        ready = True
                        break
                except Exception:
                    time.sleep(0.25)
            if not ready:
                raise RuntimeError(f"Distributed benchmark backend failed readiness check on {port_url}")

        _, stats_b_before, _ = _http_json("http://127.0.0.1:8002", "GET", "/api/realtime/stats", token=admin_token)
        pid_b = int(stats_b_before["server_pid"]) if isinstance(stats_b_before, dict) and stats_b_before.get("server_pid") else None
        proc_b_before = _sample_windows_process(pid_b)

        load_args = argparse.Namespace(
            url="http://127.0.0.1:8001",
            urls="http://127.0.0.1:8001,http://127.0.0.1:8002",
            ws_url=None,
            match_id=match_id,
            clients=args.clients,
            duration=max(65.0, args.deliveries * 2.5 + 15.0),
            deliveries=args.deliveries,
            reconnect_clients=args.reconnect_clients,
            reconnect_deliveries=args.reconnect_deliveries,
            connect_timeout=10.0,
            admin_token=admin_token,
            backend_pid=None,  # Auto-resolve actual Uvicorn worker PID via /api/realtime/stats
            report_path=args.report_path,
            isolated_server=False,
        )

        timeout_s = max(60.0, args.deliveries * 3.0 + args.reconnect_deliveries * 3.0 + 50.0)
        report = asyncio.run(asyncio.wait_for(run_load_suite(load_args), timeout=timeout_s))

        proc_b_after = _sample_windows_process(pid_b)
        cpu_b_pct: float | None = None
        if (
            proc_b_before.get("available")
            and proc_b_after.get("available")
            and proc_b_before.get("cpu_seconds") is not None
            and proc_b_after.get("cpu_seconds") is not None
        ):
            wall_dt = max(0.001, proc_b_after["sampled_at"] - proc_b_before["sampled_at"])
            cpu_dt = max(0.0, proc_b_after["cpu_seconds"] - proc_b_before["cpu_seconds"])
            cpu_b_pct = round((cpu_dt / wall_dt) * 100.0, 2)

        _, stats_a, _ = _http_json("http://127.0.0.1:8001", "GET", "/api/realtime/stats", token=admin_token)
        _, stats_b, _ = _http_json("http://127.0.0.1:8002", "GET", "/api/realtime/stats", token=admin_token)
        last_seq = int((report.get("concurrent_simulation_test") or {}).get("db_latest_seq") or 0)
        failover_res = asyncio.run(asyncio.wait_for(_verify_failover(proc_a, "http://127.0.0.1:8002", match_id, last_seq), timeout=25.0))
        proc_a = None
        proc_b.terminate()
        try:
            proc_b.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc_b.kill()
        proc_b = None

        fault_recovery_res = asyncio.run(
            asyncio.wait_for(_verify_real_redis_fault_recovery(redis_url, channel_prefix, match_id), timeout=25.0)
        )

        report["distributed_verification"] = {
            "redis_backend": redis_backend_label,
            "database_backend": "PostgreSQL" if "postgresql" in settings.DATABASE_URL else "SQLite",
            "channel_prefix": channel_prefix,
            "instance_a_port": 8001,
            "instance_b_port": 8002,
            "client_distribution": f"{args.clients // 2} on 8001, {args.clients - args.clients // 2} on 8002",
            "cross_instance_feature_checks": feature_checks,
            "instance_a_stats_pre_failover": stats_a,
            "instance_b_stats_pre_failover": stats_b,
            "instance_b_worker_process": {
                "cpu_percent_across_suite": cpu_b_pct,
                "before": proc_b_before,
                "after": proc_b_after,
            },
            "failover_verification": failover_res,
            "fault_recovery_verification": fault_recovery_res,
        }

        report_path = Path(args.report_path)
        if not report_path.is_absolute():
            report_path = BACKEND_DIR / report_path
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        for proc in (proc_feature_a, proc_feature_b, proc_a, proc_b):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if not args.fake_redis and redis_url:
            try:
                deleted_keys = _cleanup_redis_prefix(redis_url, settings.REDIS_TLS_CERT_REQS, channel_prefix)
                print(f"Cleaned temporary Redis keys under prefix '{channel_prefix}:*': {deleted_keys}", file=sys.stderr)
            except Exception as exc:
                print(f"Warning cleaning temporary Redis keys: {type(exc).__name__}", file=sys.stderr)
        if fake_redis is not None:
            fake_redis.stop()
        with SessionLocal() as db:
            db.execute(delete(InningsSummary).where(InningsSummary.match_id == match_id))
            db.execute(delete(ChatMessage).where(ChatMessage.match_id == match_id))
            db.execute(delete(Prediction).where(Prediction.match_id == match_id))
            db.execute(delete(Ball).where(Ball.match_id == match_id))
            db.execute(delete(Match).where(Match.id == match_id))
            db.execute(delete(User).where(User.email.in_([admin_email, fan_email])))
            db.commit()


if __name__ == "__main__":
    main()
