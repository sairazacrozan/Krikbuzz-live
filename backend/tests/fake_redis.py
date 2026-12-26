"""Lightweight local RESP2 TCP server for automated distributed Redis tests.

Implements only the subset of Redis commands used by Krikbuzz Live
(PING, SET/GET/DEL/EXISTS/INCR/DECR/EXPIRE/PEXPIRE/SCAN/TIME, ZSET commands,
PUBLISH/PSUBSCRIBE/SUBSCRIBE, and SCRIPT LOAD/EVAL/EVALSHA for Krikbuzz Lua scripts)
so real `redis.Redis` and `redis.asyncio.Redis` TCP connections can be tested in
environments where Docker / redis-server / Upstash credentials are not present.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import fnmatch
import hashlib
import math
import socket
import threading
import time
from typing import Any


def _encode_resp(value: Any) -> bytes:
    if value is None:
        return b"$-1\r\n"
    if isinstance(value, Exception):
        return f"-ERR {value}\r\n".encode("utf-8")
    if isinstance(value, tuple) and len(value) == 2 and value[0] == "__simple__":
        return f"+{value[1]}\r\n".encode("utf-8")
    if isinstance(value, bool):
        return f":{1 if value else 0}\r\n".encode("utf-8")
    if isinstance(value, int):
        return f":{value}\r\n".encode("utf-8")
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return b"$" + str(len(raw)).encode("ascii") + b"\r\n" + raw + b"\r\n"
    if isinstance(value, bytes):
        return b"$" + str(len(value)).encode("ascii") + b"\r\n" + value + b"\r\n"
    if isinstance(value, list):
        out = [f"*{len(value)}\r\n".encode("ascii")]
        for item in value:
            out.append(_encode_resp(item))
        return b"".join(out)
    raise TypeError(f"Unsupported RESP type: {type(value)}")


async def _read_resp_command(reader: asyncio.StreamReader) -> list[str] | None:
    line = await reader.readline()
    if not line:
        return None
    if line.startswith(b"*"):
        count = int(line[1:].strip())
        parts: list[str] = []
        for _ in range(count):
            hdr = await reader.readline()
            if not hdr or not hdr.startswith(b"$"):
                raise ValueError("Expected bulk string header")
            length = int(hdr[1:].strip())
            if length == -1:
                parts.append("")
                continue
            data = await reader.readexactly(length)
            await reader.readexactly(2)  # CRLF
            parts.append(data.decode("utf-8", errors="replace"))
        return parts
    # Inline command fallback
    decoded = line.decode("utf-8", errors="replace").strip()
    return decoded.split() if decoded else []


class FakeRespRedisServer:
    """In-process threaded asyncio RESP2 server bound to 127.0.0.1:<free_port>."""

    def __init__(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])

        self.url = f"redis://127.0.0.1:{self.port}/0"
        self._lock = threading.Lock()
        self._kv: dict[str, tuple[str, float | None]] = {}
        self._zsets: dict[str, tuple[dict[str, float], float | None]] = {}
        self._scripts: dict[str, str] = {}

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._server: asyncio.AbstractServer | None = None

        self._channels: dict[str, set[asyncio.StreamWriter]] = defaultdict(set)
        self._patterns: dict[str, set[asyncio.StreamWriter]] = defaultdict(set)
        self._pubsub_writers: set[asyncio.StreamWriter] = set()
        self._all_writers: set[asyncio.StreamWriter] = set()
        self.published_count = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5.0):
            raise RuntimeError("FakeRespRedisServer failed to start")

    def stop(self) -> None:
        if self._loop is not None and self._stop_event is not None:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def drop_all_subscribers(self) -> int:
        """Abruptly close active Pub/Sub sockets to simulate Redis connection loss."""
        if self._loop is None:
            return 0
        fut = asyncio.run_coroutine_threadsafe(self._drop_subscribers_coro(), self._loop)
        return int(fut.result(timeout=5.0))

    async def _drop_subscribers_coro(self) -> int:
        writers = list(self._pubsub_writers)
        for writer in writers:
            try:
                writer.close()
            except Exception:
                pass
        return len(writers)

    def _run_thread(self) -> None:
        asyncio.run(self._serve())

    async def _serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", self.port)
        self._ready.set()
        await self._stop_event.wait()

        for writer in list(self._all_writers):
            try:
                writer.close()
            except Exception:
                pass
        self._server.close()
        await self._server.wait_closed()

    def _purge_expired_locked(self, now_s: float) -> None:
        expired_kv = [k for k, (_, exp) in self._kv.items() if exp is not None and exp <= now_s]
        for k in expired_kv:
            del self._kv[k]
        expired_zs = [k for k, (_, exp) in self._zsets.items() if exp is not None and exp <= now_s]
        for k in expired_zs:
            del self._zsets[k]

    def _eval_script_locked(self, script: str, numkeys: int, args: list[str]) -> Any:
        keys = args[:numkeys]
        argv = args[numkeys:]
        now_s = time.time()
        self._purge_expired_locked(now_s)
        now_ms = int(now_s * 1000)

        # 1. Sliding window rate limiter Lua script
        if "ZREMRANGEBYSCORE" in script and "ZRANGE" in script and numkeys == 1:
            key = keys[0]
            window_ms = int(float(argv[0]))
            max_attempts = int(float(argv[1]))
            nonce = argv[2]
            cutoff = now_ms - window_ms

            zset, exp = self._zsets.get(key, ({}, None))
            for member in [m for m, score in zset.items() if score <= cutoff]:
                del zset[member]

            current = len(zset)
            if current >= max_attempts:
                oldest = min(zset.values())
                retry_ms = max(1.0, (oldest + window_ms) - now_ms)
                new_exp = now_s + (max(1000, window_ms) / 1000.0)
                self._zsets[key] = (zset, new_exp)
                return [0, 0, int(math.ceil(retry_ms / 1000.0))]

            member = f"{now_ms}:{nonce}"
            zset[member] = float(now_ms)
            new_exp = now_s + (max(1000, window_ms + 1000) / 1000.0)
            self._zsets[key] = (zset, new_exp)
            return [1, max(0, max_attempts - (current + 1)), 0]

        # 2. Distributed AI background RPM Lua script (3 keys)
        if "ZREMRANGEBYSCORE" in script and numkeys == 3:
            bg_key, cooldown_key, hp_key = keys
            limit = int(float(argv[0]))
            nonce = argv[1]

            if cooldown_key in self._kv:
                return 0
            hp_raw = self._kv.get(hp_key, ("0", None))[0]
            if int(hp_raw or 0) > 0:
                return 0

            zset, _ = self._zsets.get(bg_key, ({}, None))
            cutoff = now_ms - 60000
            for member in [m for m, score in zset.items() if score <= cutoff]:
                del zset[member]
            if len(zset) >= limit:
                self._zsets[bg_key] = (zset, now_s + 65.0)
                return 0
            zset[f"{now_ms}:{nonce}"] = float(now_ms)
            self._zsets[bg_key] = (zset, now_s + 65.0)
            return 1

        # 3. Distributed AI background RPM + rolling 24h RPD Lua script (4 keys)
        if "ZREMRANGEBYSCORE" in script and numkeys == 4:
            bg_rpm_key, bg_rpd_key, cooldown_key, hp_key = keys
            rpm_limit = int(float(argv[0]))
            rpd_limit = int(float(argv[1]))
            nonce = argv[2]

            if cooldown_key in self._kv:
                return 0
            hp_raw = self._kv.get(hp_key, ("0", None))[0]
            if int(hp_raw or 0) > 0:
                return 0

            rpm_zset, _ = self._zsets.get(bg_rpm_key, ({}, None))
            rpm_cutoff = now_ms - 60000
            for member in [m for m, score in rpm_zset.items() if score <= rpm_cutoff]:
                del rpm_zset[member]
            if len(rpm_zset) >= rpm_limit:
                self._zsets[bg_rpm_key] = (rpm_zset, now_s + 65.0)
                return 0

            rpd_zset, _ = self._zsets.get(bg_rpd_key, ({}, None))
            if rpd_limit > 0:
                rpd_cutoff = now_ms - 86400000
                for member in [m for m, score in rpd_zset.items() if score <= rpd_cutoff]:
                    del rpd_zset[member]
                if len(rpd_zset) >= rpd_limit:
                    self._zsets[bg_rpd_key] = (rpd_zset, now_s + 86460.0)
                    return 0

            member = f"{now_ms}:{nonce}"
            rpm_zset[member] = float(now_ms)
            self._zsets[bg_rpm_key] = (rpm_zset, now_s + 65.0)
            if rpd_limit > 0:
                rpd_zset[member] = float(now_ms)
                self._zsets[bg_rpd_key] = (rpd_zset, now_s + 86460.0)
            return 1

        raise RuntimeError("Unsupported Lua script in FakeRespRedisServer")

    def _exec_command(self, cmd_parts: list[str], writer: asyncio.StreamWriter) -> list[bytes]:
        if not cmd_parts:
            return []
        cmd = cmd_parts[0].upper()
        args = cmd_parts[1:]
        now_s = time.time()

        if cmd == "PING":
            return [_encode_resp(("__simple__", args[0] if args else "PONG"))]
        if cmd == "HELLO":
            return [_encode_resp({"server": "fake-resp2", "proto": 2} if False else [])]
        if cmd == "CLIENT":
            return [_encode_resp(("__simple__", "OK"))]
        if cmd == "QUIT":
            return [_encode_resp(("__simple__", "OK"))]
        if cmd == "SELECT":
            return [_encode_resp(("__simple__", "OK"))]
        if cmd == "TIME":
            secs = int(now_s)
            usecs = int((now_s - secs) * 1_000_000)
            return [_encode_resp([str(secs), str(usecs)])]

        if cmd == "SUBSCRIBE":
            self._pubsub_writers.add(writer)
            frames = []
            for ch in args:
                self._channels[ch].add(writer)
                frames.append(_encode_resp(["subscribe", ch, self._sub_count(writer)]))
            return frames

        if cmd == "PSUBSCRIBE":
            self._pubsub_writers.add(writer)
            frames = []
            for pat in args:
                self._patterns[pat].add(writer)
                frames.append(_encode_resp(["psubscribe", pat, self._sub_count(writer)]))
            return frames

        if cmd == "UNSUBSCRIBE":
            targets = args or [c for c, ws in self._channels.items() if writer in ws]
            frames = []
            for ch in targets:
                self._channels[ch].discard(writer)
                frames.append(_encode_resp(["unsubscribe", ch, self._sub_count(writer)]))
            return frames

        if cmd == "PUNSUBSCRIBE":
            targets = args or [p for p, ws in self._patterns.items() if writer in ws]
            frames = []
            for pat in targets:
                self._patterns[pat].discard(writer)
                frames.append(_encode_resp(["punsubscribe", pat, self._sub_count(writer)]))
            return frames

        if cmd == "PUBLISH":
            channel, msg = args[0], args[1]
            self.published_count += 1
            delivered = 0
            direct_frame = _encode_resp(["message", channel, msg])
            for target in list(self._channels.get(channel, ())):
                try:
                    target.write(direct_frame)
                    delivered += 1
                except Exception:
                    pass
            for pat, subscribers in list(self._patterns.items()):
                if fnmatch.fnmatchcase(channel, pat):
                    pframe = _encode_resp(["pmessage", pat, channel, msg])
                    for target in list(subscribers):
                        try:
                            target.write(pframe)
                            delivered += 1
                        except Exception:
                            pass
            return [_encode_resp(delivered)]

        with self._lock:
            self._purge_expired_locked(now_s)

            if cmd == "SET":
                key, val = args[0], args[1]
                nx = False
                exp_s: float | None = None
                i = 2
                while i < len(args):
                    flag = args[i].upper()
                    if flag == "NX":
                        nx = True
                        i += 1
                    elif flag == "EX" and i + 1 < len(args):
                        exp_s = now_s + int(args[i + 1])
                        i += 2
                    elif flag == "PX" and i + 1 < len(args):
                        exp_s = now_s + (int(args[i + 1]) / 1000.0)
                        i += 2
                    else:
                        i += 1
                if nx and (key in self._kv or key in self._zsets):
                    return [_encode_resp(None)]
                self._kv[key] = (val, exp_s)
                return [_encode_resp(("__simple__", "OK"))]

            if cmd == "GET":
                pair = self._kv.get(args[0])
                return [_encode_resp(pair[0] if pair is not None else None)]

            if cmd == "DEL":
                deleted = 0
                for key in args:
                    if key in self._kv:
                        del self._kv[key]
                        deleted += 1
                    if key in self._zsets:
                        del self._zsets[key]
                        deleted += 1
                return [_encode_resp(deleted)]

            if cmd == "EXISTS":
                return [_encode_resp(sum(1 for k in args if k in self._kv or k in self._zsets))]

            if cmd == "INCR":
                key = args[0]
                curr, exp = self._kv.get(key, ("0", None))
                nxt = int(curr) + 1
                self._kv[key] = (str(nxt), exp)
                return [_encode_resp(nxt)]

            if cmd == "DECR":
                key = args[0]
                curr, exp = self._kv.get(key, ("0", None))
                nxt = int(curr) - 1
                self._kv[key] = (str(nxt), exp)
                return [_encode_resp(nxt)]

            if cmd == "EXPIRE":
                key, secs = args[0], int(args[1])
                if key in self._kv:
                    val, _ = self._kv[key]
                    self._kv[key] = (val, now_s + secs)
                    return [_encode_resp(1)]
                if key in self._zsets:
                    zs, _ = self._zsets[key]
                    self._zsets[key] = (zs, now_s + secs)
                    return [_encode_resp(1)]
                return [_encode_resp(0)]

            if cmd == "SCAN":
                pattern = "*"
                if "MATCH" in [a.upper() for a in args]:
                    idx = [a.upper() for a in args].index("MATCH")
                    if idx + 1 < len(args):
                        pattern = args[idx + 1]
                all_keys = sorted(set(self._kv.keys()) | set(self._zsets.keys()))
                matched = [k for k in all_keys if fnmatch.fnmatchcase(k, pattern)]
                return [_encode_resp(["0", matched])]

            if cmd == "SCRIPT":
                sub = args[0].upper()
                if sub == "LOAD":
                    sha = hashlib.sha1(args[1].encode("utf-8")).hexdigest()
                    self._scripts[sha] = args[1]
                    return [_encode_resp(sha)]
                if sub == "FLUSH":
                    self._scripts.clear()
                    return [_encode_resp(("__simple__", "OK"))]

            if cmd == "EVAL":
                script = args[0]
                numkeys = int(args[1])
                res = self._eval_script_locked(script, numkeys, args[2:])
                return [_encode_resp(res)]

            if cmd == "EVALSHA":
                sha = args[0]
                script = self._scripts.get(sha)
                if script is None:
                    return [b"-NOSCRIPT No matching script. Please use EVAL.\r\n"]
                numkeys = int(args[1])
                res = self._eval_script_locked(script, numkeys, args[2:])
                return [_encode_resp(res)]

        return [_encode_resp(RuntimeError(f"Unsupported command {cmd}"))]

    def _sub_count(self, writer: asyncio.StreamWriter) -> int:
        count = sum(1 for ws in self._channels.values() if writer in ws)
        count += sum(1 for ws in self._patterns.values() if writer in ws)
        return count

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._all_writers.add(writer)
        try:
            while True:
                parts = await _read_resp_command(reader)
                if parts is None:
                    break
                responses = self._exec_command(parts, writer)
                for frame in responses:
                    writer.write(frame)
                await writer.drain()
                if parts and parts[0].upper() == "QUIT":
                    break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._all_writers.discard(writer)
            self._pubsub_writers.discard(writer)
            for ws in self._channels.values():
                ws.discard(writer)
            for ws in self._patterns.values():
                ws.discard(writer)
            try:
                writer.close()
            except Exception:
                pass
