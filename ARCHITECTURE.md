# Krikbuzz Live — System Architecture & Engineering Blueprint

This document describes the production architecture, data model, real-time messaging protocols, AI grounding pipelines, deployment topology, and scaling strategy of **Krikbuzz Live**.

---

## 1. High-Level System Architecture

```mermaid
flowchart TB
    subgraph Clients["Client Tier (Browser / Mobile)"]
        React["React 19 + Vite SPA\nCricket Heritage Theme\n(/, /login, /signup)"]
    end

    subgraph Edge["Vercel + Railway Edge"]
        Vercel["Vercel CDN & SPA Rewrites\n(dist/index.html)"]
        API["FastAPI + Uvicorn ASGI\nREST Routers & WebSocket Hub"]
    end

    subgraph Workers["Background Workers (Inside App Lifespan)"]
        SimExec["Dedicated 1-Thread Executor\nDemoMatchSimulator (~2.0s tick)"]
        AICoord["AICommentaryCoordinator\nBounded asyncio.Queue (max 12)"]
    end

    subgraph Data["Managed Data & Coordination Tier"]
        PG[("Neon PostgreSQL\nPool: 8 base + 12 overflow\nAuthoritative Source of Truth")]
        Redis[("Upstash Redis (TLS)\nPub/Sub Fanout, Rate Limits,\nAI Locks & RPM/RPD Quotas")]
    end

    subgraph AI["External Free-Tier AI Providers"]
        Groq["Groq Chat Completions\nopenai/gpt-oss-20b\n(Major Moments Only)"]
        Gemini["Google Gemini API\ngemini-3.5-flash-lite\n(Moderation, Ask & Summaries)"]
    end

    React <--> Vercel
    React -->|HTTPS REST + Bearer JWT| API
    React <-->|"WSS /ws?matchId=demo&since=seq"| API

    API --> PG
    API <--> Redis
    SimExec -->|"SELECT FOR UPDATE\nMatch + Ball + Predictions TX"| PG
    SimExec -->|Post-Commit Publish| Redis
    SimExec -->|Non-Blocking Enqueue| AICoord

    AICoord -->|Dist. Lock + RPM/RPD Lua| Redis
    AICoord --> Groq
    AICoord --> Gemini
    AICoord -->|Conditional Pending->Settled Write| PG
    AICoord -->|commentary_update / innings_summary| Redis

    API -->|Chat Moderation / Ask| Gemini
```

---

## 2. Technology Stack & Rationale

| Component | Chosen Technology | Engineering Rationale |
|---|---|---|
| **Web Framework** | FastAPI + Uvicorn + Pydantic v2 | Native `asyncio` WebSocket support alongside `asyncio.to_thread` / dedicated `ThreadPoolExecutor` offloading for synchronous SQLAlchemy commits and typed request/response validation. |
| **Database** | Neon PostgreSQL + SQLAlchemy 2 + Alembic | Strict relational ACID transactions, row-level `SELECT ... FOR UPDATE` locks to prevent prediction/simulator race conditions, window functions for ranked leaderboards, and versioned schema migrations. |
| **Pub/Sub & Coordination** | Upstash Redis (`rediss://` TLS) | Sub-millisecond cross-instance event broadcasting, atomic Lua sliding-window rate limits, distributed AI commentary deduplication locks (`NX + EX`), and persistent rolling 24-hour quota counters. |
| **Frontend** | React 19 + Vite 8 + React Router 7 | Lightweight modular controller/hook architecture separating WebSocket state machines from UI components, paired with centralized CSS custom properties for the Cricket Heritage design system. |
| **Security** | Argon2 (`pwdlib`/`argon2-cffi`) + PyJWT | Memory-hard password hashing resistant to GPU cracking and stateless `HS256` JWT Bearer verification with role-based access dependencies (`get_current_user`, `require_admin`). |
| **AI Providers** | Groq (`openai/gpt-oss-20b`) + Gemini (`gemini-3.5-flash-lite`) | Decouples high-volume major-moment commentary onto Groq while reserving Gemini quota strictly for high-priority chat moderation, grounded Q&A, and innings recaps. |

---

## 3. Database Schema & Entity-Relationship Diagram

PostgreSQL is the single authoritative store for matches, deliveries, users, predictions, chat messages, and innings summaries. Sequence numbers (`balls.seq`) strictly increase per match across innings and match cycles.

```mermaid
erDiagram
    USERS ||--o{ PREDICTIONS : "submits"
    USERS ||--o{ CHAT_MESSAGES : "posts"
    MATCHES ||--o{ BALLS : "records"
    MATCHES ||--o{ PREDICTIONS : "scopes"
    MATCHES ||--o{ CHAT_MESSAGES : "hosts"
    MATCHES ||--o{ INNINGS_SUMMARIES : "summarizes"

    USERS {
        int id PK
        varchar(100) name
        varchar(255) email UK "indexed, normalized lowercase"
        varchar(255) password_hash "Argon2id"
        user_role role "fan | admin"
        timestamptz created_at
    }

    MATCHES {
        varchar(64) id PK "e.g. 'demo'"
        varchar(100) team_a_name
        varchar(16) team_a_short
        varchar(100) team_b_name
        varchar(16) team_b_short
        match_status status "upcoming | live | innings_break | completed"
        int current_innings "1 | 2"
        varchar(100) batting_team
        varchar(100) bowling_team
        varchar(100) striker_name
        varchar(100) non_striker_name
        varchar(100) current_bowler_name
        int next_batter_index
        int bowler_index
        bool is_free_hit
        int runs
        int wickets
        int legal_balls "integer ball count (0..120)"
        int first_innings_total
        int target_score
        int latest_seq "strictly monotonic per match"
        int match_cycle_id ">= 1"
        varchar(255) result
        varchar(64) simulator_owner_id "distributed lease holder"
        timestamptz simulator_lease_until
        timestamptz created_at
        timestamptz updated_at
    }

    BALLS {
        int id PK
        varchar(64) match_id FK "RESTRICT delete"
        int seq "UQ(match_id, seq)"
        int match_cycle_id
        int innings "1 | 2"
        int over_number "zero-based 0..19"
        int ball_in_over "1..6"
        varchar(100) batter
        varchar(100) bowler
        int runs_off_bat
        int extra_runs
        extra_type extra_type "wide | no_ball | bye | leg_bye | NULL"
        int total_runs
        bool is_wicket
        varchar(50) wicket_type
        varchar(100) dismissed_player
        bool is_legal_delivery
        int score_runs "scoreboard snapshot after ball"
        int score_wickets
        int score_legal_balls
        text commentary
        varchar(16) commentary_source "pending | ai | fallback"
        timestamptz created_at
    }

    PREDICTIONS {
        int id PK
        int user_id FK "CASCADE delete"
        varchar(64) match_id FK "RESTRICT delete"
        int match_cycle_id
        int innings "1 | 2"
        int over_number "0..19"
        prediction_bucket bucket "0-5 | 6-10 | 11+"
        prediction_status status "pending | scored | void"
        int points_awarded "0 | 3 | 10 | NULL"
        int actual_runs
        timestamptz created_at
        timestamptz scored_at
    }

    CHAT_MESSAGES {
        int id PK
        varchar(64) match_id FK "RESTRICT delete"
        int user_id FK "CASCADE delete"
        varchar(500) text "non-empty trimmed <= 500"
        timestamptz created_at
    }

    INNINGS_SUMMARIES {
        int id PK
        varchar(64) match_id FK "RESTRICT delete"
        int match_cycle_id "UQ(match_id, match_cycle_id, innings)"
        int innings "1 | 2"
        text summary
        varchar(16) source "ai | fallback"
        text stats_snapshot_json
        timestamptz created_at
        timestamptz updated_at
    }
```

### Key Indexes & Constraints
- **`balls`:** `uq_balls_match_seq(match_id, seq)`, `ix_balls_match_cycle_seq(match_id, match_cycle_id, seq)`, `ix_balls_match_innings_seq(match_id, innings, seq)`, plus integer and extra-consistency `CHECK` constraints.
- **`predictions`:** `uq_predictions_user_match_cycle_innings_over(user_id, match_id, match_cycle_id, innings, over_number)`, `ix_predictions_match_cycle_innings_over_status`, and status/points `CHECK` constraints.
- **`chat_messages`:** `ix_chat_messages_match_id_id(match_id, id)` supporting backward (`before_id`) and reconnect forward (`after_id`) cursor pagination.

---

## 4. Authentication & Authorization Flow

1. **Signup (`POST /api/auth/signup`):** Trims `name`, normalizes `email` (`strip().lower()`), rejects duplicate emails (`HTTP 409`), hashes passwords via Argon2, and always assigns `role = UserRole.FAN` regardless of client input. Returns `{"token": ..., "user": ...}`.
2. **Login (`POST /api/auth/login`):** Normalizes `email`, verifies Argon2 hash cleanly (safely catching malformed hashes without `500`), and mints an `HS256` JWT containing numeric `sub` and `exp`.
3. **Request Verification (`app/core/dependencies.py`):**
   - `get_current_user`: Extracts `Authorization: Bearer <token>`, validates signature & expiry, ensures `sub` consists strictly of ASCII decimal digits before integer parsing, and loads the user (`401` on failure).
   - `require_admin`: Wraps `get_current_user` and raises `403` unless `user.role == UserRole.ADMIN`.
4. **Frontend Auth Persistence (`AuthContext.jsx`, `ProtectedRoute.jsx`):** Restores JWT from storage on refresh via `GET /api/auth/me`, redirects unauthenticated sessions cleanly to `/login`, and provides `/signup` for new fan onboarding.

---

## 5. Cricket Simulator Architecture

- **Modular Separation:** Scoring rules & overs math (`app/simulation/rules.py`), team rosters (`rosters.py`), weighted RNG outcomes (`generator.py`), transactional commit service (`service.py`), and async background loop (`worker.py`).
- **Executor Isolation (`DemoMatchSimulator`):** Uses a dedicated 1-worker `ThreadPoolExecutor` (`_executor`) so heavy bursts of concurrent WebSocket replays on Python's default `asyncio.to_thread` executor cannot starve the 2-second delivery ticker.
- **Distributed Lease Ownership:** Before generating a ball, `generate_next_delivery` checks/renews `simulator_owner_id` + `simulator_lease_until` inside PostgreSQL (`SELECT ... FOR UPDATE`), ensuring only one backend instance advances `demo` even when multiple replicas run.
- **Strict Integer Overs & Free Hits:** Overs track `legal_balls` (`// 6` and `% 6`). Wides/no-balls increment score and trigger `is_free_hit` on no-balls without advancing `legal_balls`; wickets are excluded during free-hit sampling in `generator.py`.
- **Cycle Continuity:** When Innings 1 hits `120` legal balls or `10` wickets, `Match` transitions to Innings 2 (`target = first_innings_total + 1`). When Innings 2 concludes, `result` is recorded and the next tick automatically opens `match_cycle_id + 1` while `seq` keeps rising monotonically.

---

## 6. WebSocket Delivery, Sequencing & Reconnect Replay

- **Single-Checkout Burst Protection (`app/routers/ws.py`):**
  1. Parses `matchId` and non-negative integer `since` (`0` default) before registering.
  2. Accepts the socket and registers a bounded outgoing `asyncio.Queue` writer task in `ConnectionManager` (`send_error_and_disconnect` cleanly flushes `1008 Match not found` if missing).
  3. Acquires a per-event-loop `asyncio.Semaphore(WS_REPLAY_DB_CONCURRENCY)` (`default=6`) and executes `_load_match_and_replay_sync(...)` in a single DB checkout — hitting a 1-SQL-query fast path (`Match.id, Match.latest_seq`) that skips `balls` whenever `latest_seq <= since`.
- **Race-Safe Replay-to-Live Handoff:** Replayed deliveries (`seq > since`) stream in ascending order via chunks while live committed broadcasts arriving after registration are buffered/deduplicated by strictly tracking the highest sent `seq`, preventing gaps, duplicates, or out-of-order deliveries during concurrent simulator ticks.
- **Client Synchronization (`liveMatchController.js`):** Maintains contiguous `lastSeq`, ignores stale REST responses older than WS state, sends periodic heartbeats (`25s` backend interval), and reconnects using jittered exponential backoff (`1s`, `2s`, `4s`, `8s`, capped at `15s`).

---

## 7. Prediction Scoring & Leaderboard Architecture

- **Zero-Based Backend / 1-Based UI Convention:** Overs are stored `0..19` in PostgreSQL and displayed `1..20` in `PredictionPanel.jsx`.
- **Over-Start Race Protection (`create_prediction`):** Locks `matches` with `SELECT ... FOR UPDATE`, rejects completed matches/past innings (`HTTP 409`), queries `balls` for *any* persisted delivery (including wides and no-balls) in that `(match_cycle_id, innings, over_number)`, and inserts `Prediction` (`PENDING`) atomically alongside `uq_predictions_user_match_cycle_innings_over`.
- **In-Transaction Atomic Settlement (`scoring_service.py`):**
  - Triggered inside `generate_next_delivery` right after `db.flush()` so the newly bowled ball is visible to `SUM(Ball.total_runs)`.
  - Completed 6-legal-ball over: awards `10` pts (exact bucket `0-5`, `6-10`, or `11+`), `3` pts (adjacent bucket), or `0` pts (2 buckets away), marking `status = 'scored'`.
  - Early innings end (all-out or target chased): scores completed overs normally and transitions partially bowled or unplayed overs to `status = 'void'`, `points_awarded = 0`, never deleting historical records.
- **Leaderboard Ranking (`leaderboard_service.py`):** Single aggregated CTE + SQL window `RANK() OVER (ORDER BY total_points DESC, correct_predictions DESC)` with deterministic tie ordering (`user_id ASC`), exposing public rankings (`/leaderboard`) and personal stats (`/leaderboard/me`), pushed live via `leaderboard_update` WS notifications.

---

## 8. Redis Distributed Event Broadcasting & Coordination

- **`RedisEventPublisher`:** Publishes post-commit events (`ball`, `commentary_update`, `leaderboard_update`, `chat_message`, `innings_summary`) tagged with `origin_instance_id` to Redis channels (`{prefix}:match:{match_id}`) with bounded timeouts (`REDIS_PUBLISH_TIMEOUT_SECONDS=0.8`). Local `ConnectionManager` receives local events directly without Redis round-trip while remote replicas skip echo from their own `instance_id`.
- **Gap Catch-Up:** When Redis reconnects or a sequence gap occurs (`seq > last_seen + 1`), `_fetch_committed_gap_events_sync(...)` reconciles missing deliveries directly from Neon PostgreSQL.
- **Atomic Lua Limiters & Quota Guards:**
  - `RedisSlidingWindowRateLimiter` enforces `5 requests / 10s` on fan chat and `10 requests / 30s` on Ask the Match across all instances.
  - `RedisDistributedQuotaCoordinator` executes `_BG_RPD_LUA` across `{prefix}:ai:commentary:bg_rpm` (`65s` TTL) and `{prefix}:ai:commentary:bg_rpd` (`86,460s` TTL), persisting both `8 RPM` and `90 RPD` across workers and process restarts.

---

## 9. AI Commentary, Moderation, Q&A & Factual Validation

- **Asynchronous Ball Commentary (`AICommentaryCoordinator`):**
  - Every ball immediately receives deterministic factual text on commit (`commentary_source="pending"`).
  - Under `COMMENTARY_MODE=major_moments`, routine balls settle instantaneously to enriched factual text (`commentary_source="fallback"`). Only wickets, sixes, and match results pass through distributed Redis lock deduplication (`ai:commentary:{match_id}:{seq}`) and quota-checked Groq `openai/gpt-oss-20b` (`max_completion_tokens >= 400`, `reasoning_effort="low"`, `User-Agent: KrikbuzzLive-API/1.0`).
  - **Strict Factual Validator (`validate_ball_commentary`):** Rejects any AI commentary claiming unconfirmed innings/match endings, mentioning invented fielder/catcher names, referencing roster players absent from `{batter, bowler, dismissed_player}`, mismatching dismissal type, or misstating scores, overs, boundaries, or runs-needed counts — falling back cleanly to `"fallback"`.
- **Fan Chat Moderation (`moderation_service.py`):** Wraps untrusted messages inside `<untrusted_chat_message id="...">...</untrusted_chat_message>`, evaluates via Gemini before persistence/broadcast, and rejects unsafe input with `HTTP 422` (fail-closed `503` on provider outage).
- **Grounded *Ask the Match* (`ai_cricket_service.py`):** Computes aggregate scoreboard, batter, bowler, and recent delivery facts strictly from PostgreSQL, rejects off-topic trivia patterns cleanly, and enforces `_verify_numeric_grounding(...)` on AI answers before returning `verified_ai` or `deterministic_fallback`.

---

## 10. Deployment Architecture

| Tier | Platform & Config | Runtime Behavior |
|---|---|---|
| **Frontend** | Vercel (`frontend/vercel.json`) | Builds Vite static assets (`npm run build -> dist`), rewrites all client routes (`/(.*)`) to `/index.html`, injects `VITE_API_URL`. |
| **Backend API** | Railway (`backend/Dockerfile`, `backend/railway.json`) | Runs `alembic upgrade head` in `preDeployCommand`, launches `uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers`, monitors `/api/health`. |
| **Database** | Neon PostgreSQL (TLS pooled) | `DB_POOL_SIZE=8`, `DB_MAX_OVERFLOW=12`, `DB_POOL_TIMEOUT_SECONDS=10.0`, `DB_CONNECT_TIMEOUT_SECONDS=5.0`. |
| **Cache / PubSub** | Upstash Redis (`rediss://`) | `REDIS_TLS_CERT_REQS=required`, exponential Pub/Sub reconnects (`0.5s–10.0s`). |

---

## 11. Scalability Strategy for 100,000 Concurrent Fans

### Verified Measured Baseline vs. Theoretical Target
- **Verified Measured Capacity:** `50` concurrent WebSocket fans in production on a single Railway replica (`405.19 ms` max live delivery latency, `3,010–3,280 ms` 50-client connect burst duration, `0` drops) and `50` clients across `2` local Uvicorn instances backed by Upstash Redis (`183.46 ms` max latency, `2.42%` CPU).
- **Theoretical Blueprint for 100,000 Concurrent Fans (Not Tested at 100k Scale):** Scaling by `2,000x` requires separating the write/simulation path, replay read path, and edge WebSocket fanout:

1. **Decouple WebSocket Edge Fanout Pods from Core Write APIs:**
   - Run **1 singleton Simulation & Scoring Worker** (strictly owning `DemoMatchSimulator` + PostgreSQL writes + AI dispatch), plus **N stateless REST API pods**, plus **20–40 dedicated WebSocket Fanout pods** (at ~`2,500–5,000` concurrent sockets/pod = ~`150–300 MB` socket/queue state per 4-GB pod, well within Linux `ulimit -n` file descriptor limits behind a Layer-4/7 load balancer).
2. **Eliminate Database Reads on Hot Reconnect / Initial Connect Bursts:**
   - Maintain an **in-Redis hot replay ring buffer** (`ZSET` / `STREAM` holding the latest `200` serialized ball events per match + cached `MatchResponse` JSON) updated post-commit by the simulator/write service.
   - `99%+` of live and reconnecting fans (`since >= latest_seq - 200`) serve missed balls directly from Redis memory in `< 2 ms`, **zero Neon PostgreSQL connections touched** — only deep historical replays (`since < latest_seq - 200`) hit a **PgBouncer-pooled Neon Read Replica**.
3. **Shard Pub/Sub & Coalesce Fanout Serialization:**
   - Serialize JSON **once per committed ball** on the broadcaster before writing pre-encoded UTF-8 frames into client queues (saving `100,000x` redundant `json.dumps` CPU work per delivery).
   - Replace single-channel Redis Pub/Sub fanout with **Redis Streams / NATS JetStream / partitioned Kafka** or regional WebSocket edge relays so subscribing `40+` pods never bottleneck one Redis CPU core.
4. **Backpressure, Jittered Reconnect & Quota Decoupling:**
   - Keep `AI_BALL_COMMENTARY_ENABLED` asynchronously detached on its own worker tier; slow AI responses must never delay frame `ball` fanout (`< 200 ms`).
   - Increase client reconnect jitter bands (`1s–30s` randomized) to smooth thundering-herd reconnection spikes after regional network flaps.

---

## 12. Engineering Trade-Offs & Limitations

- **Single-Match Writer vs. Parallelism:** Using PostgreSQL `SELECT ... FOR UPDATE` on `matches` serializes writes per match deliberately; this trades theoretical per-match write concurrency for strict `seq` monotonicity, zero prediction race conditions, and exact atomic over scoring.
- **No Heavy Local ML in Container:** Choosing quota-bounded Groq (`openai/gpt-oss-20b`) + heuristic `validate_ball_commentary` over embedded ONNX/PyTorch SLMs prioritizes `~92 MB` base container memory stability and sub-second WebSocket fanout over 24/7 per-ball LLM text generation.
- **Redis Ephemerality:** Upstash Redis is treated strictly as ephemeral fanout/lock/rate-limit state (`bg_rpd` persists across app restarts up to Redis TTL/memory), while PostgreSQL remains the durable source of truth.
