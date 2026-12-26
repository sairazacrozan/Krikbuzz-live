r"""Reusable WebSocket load, reconnection, and concurrency test suite for Krikbuzz Live.

Run from backend/:
  1. Against a running server:
     .\.venv\Scripts\python.exe tests/load_test_websocket.py --url http://127.0.0.1:8000 --match-id demo --clients 50 --deliveries 20
  2. Self-contained isolated Neon PostgreSQL + Uvicorn benchmark (safe for live demo):
     .\.venv\Scripts\python.exe tests/load_test_websocket.py --isolated-server --clients 50 --deliveries 20
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import websockets

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _derive_ws_base(http_url: str, ws_override: str | None = None) -> str:
    base = (ws_override or http_url).strip().rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):]
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):]
    return base


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile(sorted_values: list[float], pct: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 3)
    weight = rank - low
    return round(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight, 3)


def _summarize_latencies(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "count": 0,
            "min_ms": None,
            "avg_ms": None,
            "median_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
            "exceeding_1000ms": 0,
        }
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "min_ms": round(ordered[0], 3),
        "avg_ms": round(statistics.fmean(ordered), 3),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_ms": _percentile(ordered, 95.0),
        "p99_ms": _percentile(ordered, 99.0),
        "max_ms": round(ordered[-1], 3),
        "exceeding_1000ms": sum(1 for v in ordered if v > 1000.0),
    }


def _sample_windows_process(pid: int | None) -> dict[str, Any]:
    """Read process CPU seconds and RSS working-set MB via Windows API (no psutil needed)."""
    if pid is None or os.name != "nt":
        return {"available": False, "reason": "Backend PID unavailable or non-Windows host"}

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not handle:
        return {"available": False, "reason": f"Unable to open backend PID {pid}"}

    try:
        ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        ok_times = kernel32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut))
        mem = PROCESS_MEMORY_COUNTERS_EX()
        mem.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        ok_mem = psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb)

        def ft_to_sec(ft: FILETIME) -> float:
            ticks = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return ticks / 10_000_000.0

        return {
            "available": True,
            "pid": pid,
            "cpu_seconds": round(ft_to_sec(kt) + ft_to_sec(ut), 4) if ok_times else None,
            "working_set_mb": round(mem.WorkingSetSize / (1024 * 1024), 2) if ok_mem else None,
            "private_mb": round(mem.PrivateUsage / (1024 * 1024), 2) if ok_mem else None,
            "sampled_at": time.monotonic(),
        }
    finally:
        kernel32.CloseHandle(handle)


def _http_json(
    http_url: str,
    method: str,
    path: str,
    token: str | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    parsed = urlparse(http_url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn = conn_cls(parsed.hostname, port, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else None
    finally:
        conn.close()


def _estimate_clock_offset(http_url: str, max_probes: int = 28) -> dict[str, Any]:
    """Estimate (local_utc - server_utc) via HTTP Date boundary transition probes."""
    parsed = urlparse(http_url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    conn = conn_cls(parsed.hostname, port, timeout=10.0)
    prev_sec: datetime | None = None
    transitions: list[tuple[float, float]] = []
    fallback_offsets_ms: list[float] = []
    rtts_ms: list[float] = []

    try:
        for _ in range(max_probes):
            t0 = datetime.now(timezone.utc)
            m0 = time.perf_counter()
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            resp.read()
            m1 = time.perf_counter()
            t1 = datetime.now(timezone.utc)
            rtt_ms = (m1 - m0) * 1000.0
            rtts_ms.append(rtt_ms)
            date_hdr = resp.headers.get("Date")
            if date_hdr:
                srv_sec = parsedate_to_datetime(date_hdr)
                t_mid = t0 + (t1 - t0) / 2
                fallback_offsets_ms.append((t_mid - srv_sec).total_seconds() * 1000.0 - 500.0)
                if prev_sec is not None and srv_sec > prev_sec:
                    # Server clock crossed an exact integer second boundary during [t0, t1]
                    transitions.append(((t_mid - srv_sec).total_seconds() * 1000.0, rtt_ms))
                    if len(transitions) >= 2:
                        break
                prev_sec = srv_sec
            time.sleep(0.06)
    except Exception as exc:
        return {"available": False, "reason": str(exc), "clock_offset_ms": 0.0, "uncertainty_ms": None}
    finally:
        conn.close()

    if transitions:
        avg_offset = statistics.fmean(val for val, _ in transitions)
        max_half_rtt = max(rtt for _, rtt in transitions) / 2.0
        return {
            "available": True,
            "method": "http_date_second_boundary",
            "transitions_observed": len(transitions),
            "clock_offset_ms": round(avg_offset, 2),
            "uncertainty_ms": round(max_half_rtt + 60.0, 2),
            "min_http_rtt_ms": round(min(rtts_ms), 2) if rtts_ms else None,
        }

    if fallback_offsets_ms:
        return {
            "available": True,
            "method": "http_date_midpoint_coarse",
            "transitions_observed": 0,
            "clock_offset_ms": round(statistics.median(fallback_offsets_ms), 2),
            "uncertainty_ms": round(500.0 + (min(rtts_ms) / 2.0 if rtts_ms else 200.0), 2),
            "min_http_rtt_ms": round(min(rtts_ms), 2) if rtts_ms else None,
        }

    return {"available": False, "reason": "No Date header returned", "clock_offset_ms": 0.0, "uncertainty_ms": None}


@dataclass
class ClientRecorder:
    client_id: int
    since_seq: int
    ws: Any | None = None
    connected: bool = False
    connect_error: str | None = None
    close_code: int | None = None
    close_reason: str | None = None
    connect_duration_ms: float | None = None
    connected_at_mono: float = 0.0
    seqs: list[int] = field(default_factory=list)
    seen_seqs: set[int] = field(default_factory=set)
    duplicate_count: int = 0
    out_of_order_count: int = 0
    commit_latencies_ms: list[float] = field(default_factory=list)
    raw_commit_latencies_ms: list[float] = field(default_factory=list)
    commit_times_by_seq: dict[int, datetime] = field(default_factory=dict)
    recv_times_by_seq: dict[int, float] = field(default_factory=dict)
    clock_offset_ms: float = 0.0
    task: asyncio.Task[None] | None = None

    @property
    def last_contiguous_seq(self) -> int:
        cursor = self.since_seq
        for seq in sorted(self.seen_seqs):
            if seq == cursor + 1:
                cursor = seq
            elif seq > cursor + 1:
                break
        return cursor

    async def run_reader(self) -> None:
        if self.ws is None:
            return
        try:
            async for raw_msg in self.ws:
                recv_utc = datetime.now(timezone.utc)
                recv_mono = time.monotonic()
                data = json.loads(raw_msg)
                msg_type = data.get("type")
                if msg_type == "heartbeat":
                    continue
                if msg_type == "error":
                    self.connect_error = data.get("detail", "WebSocket error")
                    continue
                if msg_type != "ball":
                    continue

                seq = int(data["seq"])
                if seq in self.seen_seqs:
                    self.duplicate_count += 1
                    continue
                if self.seqs and seq <= self.seqs[-1]:
                    self.out_of_order_count += 1

                self.seen_seqs.add(seq)
                self.seqs.append(seq)
                self.recv_times_by_seq[seq] = recv_mono

                committed_raw = data.get("committed_at")
                if isinstance(committed_raw, str):
                    committed_dt = datetime.fromisoformat(committed_raw.replace("Z", "+00:00"))
                    self.commit_times_by_seq[seq] = committed_dt
                    raw_ms = (recv_utc - committed_dt).total_seconds() * 1000.0
                    self.raw_commit_latencies_ms.append(raw_ms)
                    adjusted_ms = raw_ms - self.clock_offset_ms
                    self.commit_latencies_ms.append(max(0.0, adjusted_ms))
        except websockets.exceptions.ConnectionClosed as exc:
            self.close_code = getattr(exc, "code", None)
            self.close_reason = getattr(exc, "reason", None)
            if self.ws is not None and self.close_code is None:
                self.close_code = getattr(self.ws, "close_code", None)
                self.close_reason = getattr(self.ws, "close_reason", None)
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass


async def _connect_client(
    client_id: int,
    ws_base: str,
    match_id: str,
    since_seq: int,
    connect_timeout: float,
    clock_offset_ms: float = 0.0,
) -> ClientRecorder:
    rec = ClientRecorder(client_id=client_id, since_seq=since_seq, clock_offset_ms=clock_offset_ms)
    rec.ws_base = ws_base
    uri = f"{ws_base}/ws?matchId={match_id}&since={since_seq}"
    t0 = time.perf_counter()
    try:
        rec.ws = await asyncio.wait_for(
            websockets.connect(uri, open_timeout=connect_timeout),
            timeout=connect_timeout,
        )
        rec.connected = True
        rec.connected_at_mono = time.monotonic()
        rec.connect_duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rec.task = asyncio.create_task(rec.run_reader(), name=f"ws-load-client-{client_id}")
    except Exception as exc:
        rec.connect_error = f"{type(exc).__name__}: {exc}"
    return rec


def _query_pg_activity_count() -> int | None:
    try:
        from sqlalchemy import text
        from app.database import SessionLocal

        with SessionLocal() as db:
            if db.bind is not None and db.bind.dialect.name == "postgresql":
                return int(
                    db.execute(
                        text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")
                    ).scalar()
                    or 0
                )
    except Exception:
        pass
    return None


def _read_server_stats(http_url: str, admin_token: str | None) -> dict[str, Any]:
    if not admin_token:
        return {"available": False, "reason": "No admin token provided"}
    try:
        st, data = _http_json(http_url, "GET", "/api/realtime/stats", token=admin_token, timeout=5.0)
        if st == 200:
            return {"available": True, **data}
        return {"available": False, "reason": f"HTTP {st}"}
    except Exception as exc:
        return {"available": False, "reason": str(exc)}


async def run_load_suite(args: argparse.Namespace) -> dict[str, Any]:
    raw_urls = [u.strip().rstrip("/") for u in (args.urls or "").split(",") if u.strip()]
    http_urls = raw_urls or [args.url.rstrip("/")]
    http_url = http_urls[0]
    ws_bases = [_derive_ws_base(u, args.ws_url if len(http_urls) == 1 else None) for u in http_urls]
    ws_base = ws_bases[0]
    match_id = args.match_id
    admin_token = args.admin_token
    backend_pid = args.backend_pid

    spawned_proc: subprocess.Popen[Any] | None = None
    cleanup_match_id: str | None = None
    cleanup_admin_email: str | None = None

    try:
        if args.isolated_server:
            from app.core.security import create_access_token, hash_password
            from app.database import SessionLocal
            from app.models import Match, MatchStatus, User, UserRole

            match_id = f"load_{uuid.uuid4().hex[:10]}"
            cleanup_match_id = match_id
            cleanup_admin_email = f"load_adm_{uuid.uuid4().hex[:8]}@example.com"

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
                    name="Load Test Admin",
                    email=cleanup_admin_email,
                    password_hash=hash_password("LoadAdmin@123"),
                    role=UserRole.ADMIN,
                )
                db.add(adm)
                db.commit()
                db.refresh(adm)
                admin_token = create_access_token(adm.id)

            port = _find_free_port()
            http_url = f"http://127.0.0.1:{port}"
            ws_base = f"ws://127.0.0.1:{port}"

            env = os.environ.copy()
            env["SIMULATOR_ENABLED"] = "true"
            env["SIMULATOR_MATCH_ID"] = match_id
            env["SIMULATOR_INTERVAL_SECONDS"] = "2.0"

            spawned_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    "warning",
                ],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            backend_pid = spawned_proc.pid

            ready = False
            for _ in range(50):
                try:
                    st, _ = _http_json(http_url, "GET", "/api/health", timeout=2.0)
                    if st == 200:
                        ready = True
                        break
                except Exception:
                    await asyncio.sleep(0.2)
            if not ready:
                raise RuntimeError("Isolated Uvicorn server failed to start in time")

        # Baseline state and resource snapshot
        st_m, matches = await asyncio.to_thread(
            _http_json, http_url, "GET", "/api/matches", None, 20.0
        )
        if st_m != 200 or not isinstance(matches, list):
            raise RuntimeError(f"GET /api/matches failed with HTTP {st_m}")
        target = next((m for m in matches if m["id"] == match_id), None)
        if target is None:
            raise RuntimeError(f"Match '{match_id}' not found on {http_url}")

        baseline_seq = int(target["latest_seq"])
        clock_sync = await asyncio.to_thread(_estimate_clock_offset, http_url)
        clock_offset_ms = float(clock_sync.get("clock_offset_ms") or 0.0)
        server_stats_before = await asyncio.to_thread(_read_server_stats, http_url, admin_token)
        if server_stats_before.get("server_pid"):
            backend_pid = int(server_stats_before["server_pid"])
        proc_before = _sample_windows_process(backend_pid)
        pg_before = await asyncio.to_thread(_query_pg_activity_count) if args.isolated_server else None

        # =====================================================================
        # Phase 1: Mandatory N-client (default 50) live load test
        # =====================================================================
        clients = await asyncio.gather(
            *[
                _connect_client(
                    i,
                    ws_bases[i % len(ws_bases)],
                    match_id,
                    baseline_seq,
                    args.connect_timeout,
                    clock_offset_ms=clock_offset_ms,
                )
                for i in range(args.clients)
            ]
        )
        successful_connections = sum(1 for c in clients if c.connected)
        failed_connections = args.clients - successful_connections

        target_end_seq = baseline_seq + args.deliveries
        deadline = time.monotonic() + args.duration

        while time.monotonic() < deadline:
            if all(len(c.seen_seqs) >= args.deliveries and c.last_contiguous_seq >= target_end_seq for c in clients if c.connected):
                break
            await asyncio.sleep(0.25)

        proc_peak = _sample_windows_process(backend_pid)
        server_stats_peak = await asyncio.to_thread(_read_server_stats, http_url, admin_token)
        pg_peak = await asyncio.to_thread(_query_pg_activity_count) if args.isolated_server else None

        # Compute Phase 1 metrics across all clients
        all_phase1_seqs = set()
        for c in clients:
            all_phase1_seqs.update(c.seen_seqs)
        phase1_expected_seqs = sorted(s for s in all_phase1_seqs if s > baseline_seq)[: args.deliveries]
        if len(phase1_expected_seqs) < args.deliveries:
            # Use max contiguous seq observed if fewer than target arrived before timeout
            max_seen = max(all_phase1_seqs) if all_phase1_seqs else baseline_seq
            phase1_expected_seqs = list(range(baseline_seq + 1, max_seen + 1))

        expected_set = set(phase1_expected_seqs)
        all_commit_latencies: list[float] = []
        all_raw_latencies: list[float] = []
        total_dups = 0
        total_ooo = 0
        total_missing = 0
        actual_msgs = 0
        identical_sequences = True

        for c in clients:
            if not c.connected:
                continue
            matched_seqs = c.seen_seqs & expected_set
            actual_msgs += len(matched_seqs)
            total_dups += c.duplicate_count
            total_ooo += c.out_of_order_count
            all_commit_latencies.extend(c.commit_latencies_ms)
            all_raw_latencies.extend(c.raw_commit_latencies_ms)
            missing_for_client = expected_set - c.seen_seqs
            total_missing += len(missing_for_client)
            if not expected_set.issubset(c.seen_seqs):
                identical_sequences = False

        # Clock-skew-free spread across connected clients for each seq
        spreads_ms: list[float] = []
        for sq in phase1_expected_seqs:
            ts = [c.recv_times_by_seq[sq] for c in clients if c.connected and sq in c.recv_times_by_seq]
            if len(ts) >= 2:
                spreads_ms.append((max(ts) - min(ts)) * 1000.0)

        # Compute inter-delivery intervals from committed_at timestamps on client 0
        intervals_ms: list[float] = []
        ref_client = next((c for c in clients if c.connected and c.commit_times_by_seq), None)
        if ref_client is not None:
            ordered_seqs = sorted(ref_client.commit_times_by_seq.keys())
            for i in range(1, len(ordered_seqs)):
                dt_prev = ref_client.commit_times_by_seq[ordered_seqs[i - 1]]
                dt_curr = ref_client.commit_times_by_seq[ordered_seqs[i]]
                intervals_ms.append((dt_curr - dt_prev).total_seconds() * 1000.0)

        expected_total_msgs = successful_connections * len(phase1_expected_seqs)
        delivery_success_pct = (
            round((min(actual_msgs, expected_total_msgs) / expected_total_msgs) * 100.0, 2)
            if expected_total_msgs > 0
            else 0.0
        )

        # =====================================================================
        # Phase 2: Reconnection stress test (disconnect 10 clients, wait >=10 balls, reconnect)
        # =====================================================================
        connected_phase1 = [c for c in clients if c.connected]
        reconnect_count = min(args.reconnect_clients, len(connected_phase1))
        reconnecting_subset = connected_phase1[:reconnect_count]
        staying_subset = connected_phase1[reconnect_count:]

        reconnect_cursors: dict[int, int] = {}
        for c in reconnecting_subset:
            reconnect_cursors[c.client_id] = c.last_contiguous_seq
            await c.close()

        min_cursor = min(reconnect_cursors.values()) if reconnect_cursors else baseline_seq
        reconnect_target_seq = min_cursor + args.reconnect_deliveries
        reconnect_deadline = time.monotonic() + max(30.0, args.reconnect_deliveries * 3.0)

        while time.monotonic() < reconnect_deadline:
            if staying_subset and all(c.last_contiguous_seq >= reconnect_target_seq for c in staying_subset if c.connected):
                break
            await asyncio.sleep(0.25)

        reconnected_clients = await asyncio.gather(
            *[
                _connect_client(
                    c.client_id,
                    getattr(c, "ws_base", ws_base),
                    match_id,
                    reconnect_cursors[c.client_id],
                    args.connect_timeout,
                    clock_offset_ms=clock_offset_ms,
                )
                for c in reconnecting_subset
            ]
        )

        # Allow reconnected clients to replay missed balls AND receive 2 more live balls
        live_after_reconnect_target = reconnect_target_seq + 2
        post_reconnect_deadline = time.monotonic() + 15.0
        while time.monotonic() < post_reconnect_deadline:
            if all(c.last_contiguous_seq >= live_after_reconnect_target for c in reconnected_clients if c.connected):
                break
            await asyncio.sleep(0.2)

        reconnect_ok = 0
        reconnect_dups = 0
        reconnect_ooo = 0
        reconnect_gaps = 0
        replayed_counts: list[int] = []

        for rc in reconnected_clients:
            reconnect_dups += rc.duplicate_count
            reconnect_ooo += rc.out_of_order_count
            expected_missed = set(range(rc.since_seq + 1, live_after_reconnect_target + 1))
            missing = expected_missed - rc.seen_seqs
            reconnect_gaps += len(missing)
            replayed_counts.append(len(rc.seen_seqs))
            if rc.connected and not missing and rc.duplicate_count == 0 and rc.out_of_order_count == 0:
                reconnect_ok += 1

        reconnection_success_rate = (
            round((reconnect_ok / reconnect_count) * 100.0, 2) if reconnect_count > 0 else 100.0
        )

        active_clients = staying_subset + reconnected_clients

        # =====================================================================
        # Phase 3: Concurrent manual admin simulation while auto-simulator runs
        # =====================================================================
        concurrent_admin_report: dict[str, Any] = {"skipped": True, "reason": "No admin token"}
        if admin_token:
            manual_http_latencies_ms: list[float] = []
            manual_seqs: list[int] = []

            for _ in range(5):
                await asyncio.sleep(0.6)
                t_req = time.monotonic()
                st_sim, sim_payload = await asyncio.to_thread(
                    _http_json,
                    http_url,
                    "POST",
                    f"/api/matches/{match_id}/simulate",
                    admin_token,
                    10.0,
                )
                if st_sim != 200 or not sim_payload:
                    raise RuntimeError(f"Admin simulate failed with HTTP {st_sim}")
                seq_num = int(sim_payload["ball"]["seq"])
                manual_seqs.append(seq_num)

                # Wait for all active clients to receive seq_num
                wait_end = time.monotonic() + 5.0
                while time.monotonic() < wait_end:
                    if all(seq_num in c.seen_seqs for c in active_clients if c.connected):
                        break
                    await asyncio.sleep(0.05)

                recv_times = [
                    c.recv_times_by_seq[seq_num]
                    for c in active_clients
                    if c.connected and seq_num in c.recv_times_by_seq
                ]
                if recv_times:
                    manual_http_latencies_ms.append((max(recv_times) - t_req) * 1000.0)

            await asyncio.sleep(0.5)
            _, post_matches = await asyncio.to_thread(_http_json, http_url, "GET", "/api/matches")
            final_match = next((m for m in post_matches if m["id"] == match_id), None)
            db_latest_seq = int(final_match["latest_seq"]) if final_match else None

            all_contiguous_ok = all(
                c.duplicate_count == 0 and c.out_of_order_count == 0 and all(ms in c.seen_seqs for ms in manual_seqs)
                for c in active_clients
                if c.connected
            )
            concurrent_admin_report = {
                "skipped": False,
                "manual_deliveries_triggered": len(manual_seqs),
                "manual_seqs": manual_seqs,
                "all_clients_received_manual_in_order": all_contiguous_ok,
                "db_latest_seq": db_latest_seq,
                "http_request_to_all_clients_receive_ms": _summarize_latencies(manual_http_latencies_ms),
            }

        # =====================================================================
        # Phase 4: Disconnect all clients and verify resource release
        # =====================================================================
        await asyncio.gather(*[c.close() for c in active_clients])
        await asyncio.sleep(0.4)

        proc_after = _sample_windows_process(backend_pid)
        server_stats_after = await asyncio.to_thread(_read_server_stats, http_url, admin_token)
        pg_after = await asyncio.to_thread(_query_pg_activity_count) if args.isolated_server else None

        cpu_pct: float | None = None
        if (
            proc_before.get("available")
            and proc_peak.get("available")
            and proc_before.get("cpu_seconds") is not None
            and proc_peak.get("cpu_seconds") is not None
        ):
            wall_dt = max(0.001, proc_peak["sampled_at"] - proc_before["sampled_at"])
            cpu_dt = max(0.0, proc_peak["cpu_seconds"] - proc_before["cpu_seconds"])
            cpu_pct = round((cpu_dt / wall_dt) * 100.0, 2)

        latency_summary = _summarize_latencies(all_commit_latencies)

        report = {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "config": {
                "url": http_url,
                "urls": http_urls,
                "ws_base": ws_base,
                "ws_bases": ws_bases,
                "match_id": match_id,
                "isolated_server": args.isolated_server,
                "clients": args.clients,
                "expected_deliveries": args.deliveries,
                "reconnect_clients": reconnect_count,
                "reconnect_deliveries": args.reconnect_deliveries,
            },
            "load_test": {
                "total_connected_clients": args.clients,
                "successful_connections": successful_connections,
                "failed_connections": failed_connections,
                "failed_connection_errors": [c.connect_error for c in clients if not c.connected][:10],
                "early_close_reasons": [
                    {"client_id": c.client_id, "code": c.close_code, "reason": c.close_reason, "seen": len(c.seen_seqs)}
                    for c in clients
                    if c.connected and (c.close_code is not None or not expected_set.issubset(c.seen_seqs))
                ][:15],
                "max_connect_handshake_ms": max((c.connect_duration_ms for c in clients if c.connect_duration_ms is not None), default=None),
                "deliveries_generated": len(phase1_expected_seqs),
                "expected_messages_received": expected_total_msgs,
                "actual_messages_received": actual_msgs,
                "delivery_success_percentage": delivery_success_pct,
                "identical_sequences_across_clients": identical_sequences,
                "duplicate_count": total_dups,
                "missing_delivery_count": total_missing,
                "out_of_order_delivery_count": total_ooo,
                "clock_synchronization": clock_sync,
                "commit_to_receive_latency": latency_summary,
                "raw_unadjusted_latency_ms": _summarize_latencies(all_raw_latencies),
                "per_delivery_50_client_spread_ms": _summarize_latencies(spreads_ms),
                "inter_delivery_interval_ms": _summarize_latencies(intervals_ms),
            },
            "reconnection_test": {
                "disconnected_clients": reconnect_count,
                "remaining_live_clients": len(staying_subset),
                "remaining_live_clients_uninterrupted": all(
                    c.connected
                    and c.duplicate_count == 0
                    and c.out_of_order_count == 0
                    and set(range(baseline_seq + 1, live_after_reconnect_target + 1)).issubset(c.seen_seqs)
                    for c in staying_subset
                ),
                "reconnected_ok": reconnect_ok,
                "reconnection_success_rate": reconnection_success_rate,
                "replayed_and_live_counts_per_client": replayed_counts,
                "duplicate_count": reconnect_dups,
                "missing_delivery_count": reconnect_gaps,
                "out_of_order_delivery_count": reconnect_ooo,
            },
            "concurrent_simulation_test": concurrent_admin_report,
            "resources": {
                "backend_cpu_percent_during_load": cpu_pct if cpu_pct is not None else "not_measured (PID unavailable)",
                "process_before": proc_before,
                "process_peak_load": proc_peak,
                "process_after_disconnect": proc_after,
                "server_stats_before": server_stats_before,
                "server_stats_peak_load": server_stats_peak,
                "server_stats_after_disconnect": server_stats_after,
                "pg_stat_activity_connections": (
                    {"before": pg_before, "peak": pg_peak, "after": pg_after}
                    if args.isolated_server
                    else "not_measured (external server)"
                ),
            },
        }

        report_path = Path(args.report_path)
        if not report_path.is_absolute():
            report_path = BACKEND_DIR / report_path
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    finally:
        if spawned_proc is not None:
            spawned_proc.terminate()
            try:
                spawned_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                spawned_proc.kill()

        if cleanup_match_id or cleanup_admin_email:
            from sqlalchemy import delete
            from app.database import SessionLocal
            from app.models import Ball, Match, User

            with SessionLocal() as db:
                if cleanup_match_id:
                    db.execute(delete(Ball).where(Ball.match_id == cleanup_match_id))
                    db.execute(delete(Match).where(Match.id == cleanup_match_id))
                if cleanup_admin_email:
                    db.execute(delete(User).where(User.email == cleanup_admin_email))
                db.commit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Krikbuzz Live WebSocket 50-client load & reliability test")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Backend HTTP base URL")
    parser.add_argument(
        "--urls",
        default=None,
        help="Comma-separated backend HTTP URLs for multi-instance fanout load test (e.g. http://127.0.0.1:8001,http://127.0.0.1:8002)",
    )
    parser.add_argument("--ws-url", default=None, help="Optional explicit WebSocket base URL")
    parser.add_argument("--match-id", default="demo", help="Target match ID")
    parser.add_argument("--clients", type=int, default=50, help="Concurrent WebSocket clients (default: 50)")
    parser.add_argument("--duration", type=float, default=65.0, help="Max load-phase duration in seconds")
    parser.add_argument("--deliveries", type=int, default=20, help="Expected consecutive deliveries (default: 20)")
    parser.add_argument("--reconnect-clients", type=int, default=10, help="Clients to disconnect & reconnect (default: 10)")
    parser.add_argument("--reconnect-deliveries", type=int, default=10, help="Missed deliveries during disconnect (default: 10)")
    parser.add_argument("--connect-timeout", type=float, default=10.0, help="Per-client connect timeout seconds")
    parser.add_argument("--admin-token", default=None, help="Optional admin JWT for concurrent simulation & server stats")
    parser.add_argument("--backend-pid", type=int, default=None, help="Optional backend PID for CPU/memory sampling")
    parser.add_argument("--report-path", default="tests/load_test_report.json", help="Output JSON report path")
    parser.add_argument(
        "--isolated-server",
        action="store_true",
        help="Spawn an isolated local Uvicorn server with a temporary Neon match (never touches demo)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    overall_timeout = max(30.0, args.duration + args.reconnect_deliveries * 3.0 + 40.0)
    report = asyncio.run(asyncio.wait_for(run_load_suite(args), timeout=overall_timeout))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
