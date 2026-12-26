# Krikbuzz Live

**A real-time cricket experience powered by AI, live streaming and intelligent fan engagement.**

![FastAPI](https://img.shields.io/badge/Backend-FastAPI-20543C?style=flat-square&logo=fastapi&logoColor=FFFDF7)
![React](https://img.shields.io/badge/Frontend-React%2019%20%2B%20Vite-203A2B?style=flat-square&logo=react&logoColor=FFFDF7)
![PostgreSQL](https://img.shields.io/badge/Database-Neon%20PostgreSQL-28784C?style=flat-square&logo=postgresql&logoColor=FFFDF7)
![Redis](https://img.shields.io/badge/Pub%2FSub-Upstash%20Redis-9F3934?style=flat-square&logo=redis&logoColor=FFFDF7)
![AI](https://img.shields.io/badge/AI-Groq%20%2B%20Gemini-B59450?style=flat-square)
![Backend Tests](https://img.shields.io/badge/Backend%20Tests-85%20Passing-20543C?style=flat-square)
![Frontend Tests](https://img.shields.io/badge/Frontend%20Tests-22%20Passing-20543C?style=flat-square)
![Lint](https://img.shields.io/badge/Lint-0%20Warnings%20%2F%200%20Errors-28784C?style=flat-square)

---

## 1. Project Overview

### The Problem
Live sports applications face three compounding engineering challenges under real fan traffic:
1. **Stale and Fragile Real-Time Delivery:** Naive HTTP polling wastes bandwidth, while naive WebSocket fanout drops frames on mobile network drops, delivers out-of-order events across server restarts, or stalls concurrent connection bursts against database pools.
2. **Race Conditions in Live Engagement:** Submitting over predictions as an over begins, scoring completed overs atomically, and moderating live fan chat bursts require strict transactional and distributed concurrency controls.
3. **Unbounded AI Cost and Hallucinations:** Generating live commentary and answering fan questions with LLMs can quickly exhaust free-tier API quotas or hallucinate fabricated player names and scores unless strictly grounded and budget-governed.

### The Solution
**Krikbuzz Live** is a full-stack real-time T20 match centre combining an always-live transactional cricket simulation engine, persistent PostgreSQL sequence-based WebSocket replay, Redis Pub/Sub horizontal scaling, atomic over-prediction settlement, live competitive leaderboards, AI-moderated fan chat, grounded Q&A, and quota-aware AI commentary — wrapped in an editorial **Cricket Heritage** interface. See [ARCHITECTURE.md](ARCHITECTURE.md) for the complete system design, ER schema, and scaling blueprint.

---

## 2. Live Demo

| Service | URL |
|---|---|
| **Frontend (Vercel)** | https://krikbuzz-live-topaz-tau.vercel.app |
| **Backend API (Railway)** | https://krikbuzz-live-api-production-c9566244.up.railway.app |
| **Swagger / OpenAPI Docs** | https://krikbuzz-live-api-production-c9566244.up.railway.app/docs |
| **Architecture Blueprint** | [ARCHITECTURE.md](ARCHITECTURE.md) |

### Safe Reviewer Demo Access (Non-Privileged Fan Account)
No default passwords or privileged administrator credentials are seeded or committed to the repository (`backend/app/seed.py` seeds only the `demo` match). To test every fan-facing feature safely in production:
1. Open https://krikbuzz-live-topaz-tau.vercel.app/signup (or click **Sign Up** on `/login`).
2. Create any temporary Fan account (all public signups enforce `role="fan"` server-side; admin controls remain protected with `HTTP 403`).
3. Verify the **Live Match Centre** (`/`), submit an over prediction under **Predictions**, watch automatic settlement on the **Leaderboard**, test **Fan Chat** moderation & rate limits, and query **Ask the Match**.

---

## 3. Feature Completion Status

| Module | Status | Implementation & Verification Notes |
|---|---|---|
| Authentication & Role-Based Access | Complete | Argon2 hashing, JWT Bearer auth, normalized email login, `/login`, `/signup`, `fan`/`admin` RBAC (`401`/`403`) |
| Always-Live T20 Simulation Engine | Complete | PostgreSQL row-locked `demo` match (`KST` vs `CRY`), ~2s ticks, innings/cycle transitions, distributed leases |
| WebSocket Hub, Replay & Reconnect | Complete | `/ws?matchId=demo&since=N`, bounded queues, 25s heartbeats, backoff `1s–15s`, zero-loss sequence replay |
| Over Predictions & Auto-Scoring | Complete | Transactional over-start lock, `10 / 3 / 0` pts scoring, incomplete-over voiding, live leaderboard updates |
| Fan Chat & AI Moderation | Complete | Redis Lua `5 / 10s` rolling rate limit, Gemini safety moderation (`422` rejection, `201` persistence + WS broadcast) |
| Ask the Match & Innings Summaries | Complete | Grounded PostgreSQL match context, numeric verification guard, persistent cycle summaries |
| AI Ball Commentary (Groq GPT-OSS 20B) | Major-Moment Mode | Live on major moments (`8 RPM / 90 RPD` cap) with `validate_ball_commentary(...)`; routine deliveries use instant deterministic `fallback` |
| Admin Simulation & Stats Controls | Complete (RBAC) | `POST /api/matches/{id}/simulate` and `/api/realtime/stats` enforced via `require_admin` (`403` verified for fans; admin trigger verified in unit/distributed suites) |
| Cricket Heritage Responsive UI | Complete | Desktop/mobile design, unit/controller suites & Vite build passing; live browser DevTools session requires local Chrome remote debugging |

---

## 3. Key Features

- **Always-Live T20 Cricket Simulation:** Automated 20-over T20 simulation engine between *Krikbuzz Strikers (KST)* and *Coastal Royals (CRY)* delivering one ball every ~2 seconds with distributed database lease ownership, automatic innings transitions, chases, and continuous match cycles.
- **Real-Time Scoreboard:** Live team scores, overs (`integer // 6` and `% 6`), current and required run rates, striker/non-striker/bowler state, free-hit indicator, chase targets, and recent delivery badges (`0`, `1`, `2`, `3`, `4`, `6`, `W`, `Wd`, `Nb`, `B`, `Lb`).
- **Ball-by-Ball Commentary:** Immediate deterministic factual descriptions on every committed delivery, updated asynchronously in place when live AI commentary settles.
- **AI Commentary for Major Cricket Moments:** Quota-governed live commentary via Groq (`openai/gpt-oss-20b`) focused on high-impact deliveries (wickets, sixes, match finishes) with instant deterministic factual fallback labeled transparently as `fallback`.
- **Over Predictions:** Registered fans predict total runs (`0-5`, `6-10`, `11+`) for upcoming overs (1–20 UI mapped to zero-based `0..19` backend overs), locked transactionally the moment the first legal or illegal ball of an over is bowled.
- **Automatic Prediction Scoring:** Atomic in-transaction scoring on every sixth legal delivery (`10` pts exact, `3` pts adjacent, `0` pts miss) and deterministic voiding of incomplete/unplayed overs when an innings closes early.
- **Live Leaderboard & Personal Stats:** SQL window-ranked live cycle standings with competitive ties (`points DESC`, `correct_predictions DESC`, `user_id ASC`), personal accuracy metrics, historical cycle filtering, and real-time `leaderboard_update` WebSocket notifications.
- **Real-Time Fan Chat:** Persistent match chat streamed across instances via Redis Pub/Sub and WebSockets with cursor-based pagination (`before_id` / `after_id`), automatic deduplication, and `5 attempts / 10s` distributed rolling-window rate limiting.
- **AI-Powered Chat Moderation:** Fail-closed prompt-injection-resistant moderation evaluating untrusted chat input before persistence or broadcast, rejecting abusive/unsafe messages with `HTTP 422` while allowing normal cricket banter.
- **Ask the Match:** Grounded fan Q&A built exclusively from persisted PostgreSQL `Match` and `Ball` aggregates with server-side numeric claim verification against fabricated scores or run rates.
- **AI Innings Summaries:** Persistent end-of-innings and match recaps (`innings_summaries` table) upgraded from AI when quota permits and preserved across match cycles.
- **Secure Authentication & Role-Based Access:** Argon2 password hashing, stateless JWT Bearer tokens, fan vs. administrator route enforcement, and fail-closed authorization boundaries.
- **Automatic WebSocket Reconnection & Replay:** Single-writer bounded client queues, 25s heartbeats, exponential backoff with jitter (`1s` to `15s`), contiguous cursor tracking, and race-safe PostgreSQL gap catch-up.
- **Responsive Cricket Heritage Interface:** Accessible warm-ivory (`#F5F0E5`), deep forest green (`#20543C`), and antique gold (`#B59450`) editorial design using Playfair Display headings and tabular numerals across desktop and mobile viewports.

---

## 4. Technology Stack

| Layer | Technologies Used |
|---|---|
| **Frontend** | React 19, Vite 8, React Router 7, Lucide React, CSS Design Tokens (Cricket Heritage), Oxlint |
| **Backend** | Python 3.12, FastAPI, Uvicorn, Pydantic v2 & Pydantic Settings |
| **Database & ORM** | Neon PostgreSQL (serverless Postgres), SQLAlchemy 2, Alembic Migrations, `psycopg` 3 |
| **Realtime & Caching** | Native FastAPI WebSockets, Upstash Redis (`rediss://` TLS Pub/Sub, Lua sliding-window limiters, distributed AI locks) |
| **Authentication & Security** | Argon2 (`pwdlib` + `argon2-cffi`), PyJWT (`HS256` Bearer tokens), Role-Based Access Control (`fan` / `admin`) |
| **AI Providers** | Groq Chat Completions (`openai/gpt-oss-20b` for major-moment commentary), Google Gemini (`gemini-3.5-flash-lite` for moderation, Ask the Match, and innings summaries) |
| **Deployment** | Railway (`backend/Dockerfile` + `railway.json`), Vercel (`frontend/vercel.json`), Render config fallback (`render.yaml`) |

---

## 5. System Architecture

```mermaid
flowchart LR
    Client["React 19 Frontend (Vercel)\nCricket Heritage UI"] -->|HTTPS REST + JWT| API["FastAPI REST Routers\n(Railway / Uvicorn)"]
    Client <-->|WSS /ws?matchId=demo&since=seq| WSHub["WebSocket ConnectionManager\nBounded Per-Client Queues"]

    API --> Sim["Cricket Simulator\n& Scoring Service"]
    Worker["Background DemoMatchSimulator\nDedicated 1-Thread Executor"] --> Sim

    Sim -->|SELECT FOR UPDATE\nAtomic Ball + Score + Predictions| PG[("Neon PostgreSQL\nAuthoritative State & Replay")]
    API --> PG
    WSHub -->|Fast-Path & Gap Replay| PG

    Sim -->|Post-Commit Event| Pub["RedisEventPublisher\n/ In-Memory Fallback"]
    API -->|Chat & Admin Events| Pub
    Pub <-->|TLS Pub/Sub + Lua Quotas| Redis[("Upstash Redis\nRate Limits, Locks & Fanout")]
    Pub --> WSHub

    Worker -->|Async Non-Blocking Queue| AIWorker["AICommentaryCoordinator"]
    AIWorker -->|Major Moments\n8 RPM / 90 RPD Budget| Groq["Groq API\nopenai/gpt-oss-20b"]
    API -->|High-Priority Authored Calls| Gemini["Google Gemini API\ngemini-3.5-flash-lite"]
    AIWorker -->|Innings Summaries| Gemini
    AIWorker -->|Persist AI / Fallback + Publish| PG
    AIWorker --> Pub
```

---

## 6. How It Works

### 1. Transactional Ball Delivery & Atomic Scoring
1. `DemoMatchSimulator` executes on an isolated single-thread `ThreadPoolExecutor` every `2.0` seconds (immune to default asyncio threadpool saturation during WebSocket bursts) while holding a PostgreSQL simulator lease.
2. `generate_next_delivery(...)` opens a transaction, acquires a row-level lock (`SELECT ... FOR UPDATE`) on `matches`, samples a realistic T20 outcome (`generator.py`), updates scoreboard state, increments `seq = latest_seq + 1`, and writes immediate factual commentary (`commentary_source="pending"`).
3. Inside the same transaction, `score_predictions_for_delivery(...)` checks if the delivery completed an over (`6` legal balls) or closed the innings, computes `SUM(Ball.total_runs)` for that over, awards `10 / 3 / 0` points on `pending` predictions, and voids any uncompleted or unplayed overs. Both `Ball`, `Match`, and scored `Prediction` rows commit atomically.

### 2. Real-Time Broadcasting & Reconnection Replay
- Only after commit does `publish_delivery_result(...)` publish the `ball` (and optional `leaderboard_update`) payload to `RedisEventPublisher`.
- Every backend instance subscribes to Upstash Redis channels (`{prefix}:match:{match_id}`) and pushes frames into bounded per-client `asyncio.Queue` writer tasks so slow clients never block healthy fans.
- On WebSocket connect (`/ws?matchId=demo&since=N`), a single consolidated `_load_match_and_replay_sync(...)` DB checkout verifies match existence and skips querying `balls` entirely when `Match.latest_seq <= since`. Concurrent WS replay DB checkouts are bounded (`WS_REPLAY_DB_CONCURRENCY=6`), protecting pool headroom (`DB_POOL_SIZE=8`, `DB_MAX_OVERFLOW=12`).
- Reconnecting clients send their last contiguous `seq`; the server streams missed committed balls from PostgreSQL in ascending order, deduplicates overlapping live frames during handoff, and triggers client-side state catch-up if sequence gaps appear.

### 3. Quota-Aware AI Architecture & Factual Fallback
Because continuous 2-second simulation generates ~`43,200` deliveries/day while zero-cost quotas provide `10 RPM / 100 RPD` on Groq and `~500 RPD` on Gemini (and small free containers cannot host local LLMs without `OOMKilled` / CPU contention):
- **Never Claiming Continuous Per-Ball LLM Inference:** Krikbuzz Live does **not** invoke an external LLM for every routine dot ball or single.
- **Major-Moment AI Strategy (`COMMENTARY_MODE=major_moments`):** Routine deliveries settle immediately to enriched deterministic factual commentary (`commentary_source="fallback"`). Only high-drama events (~`9.5%` of balls: wickets, sixes, match finishes) are eligible for live Groq inference (`openai/gpt-oss-20b`, `max_completion_tokens >= 400`, `reasoning_effort="low"`), governed by a Redis-backed `8 RPM` and rolling 24h `90 RPD` Lua budget (`RedisDistributedQuotaCoordinator`) shared across workers and restarts.
- **Protected High-Priority Budget:** Gemini (`gemini-3.5-flash-lite`) is kept isolated for **Fan Chat Moderation**, **Ask the Match**, and **Innings Summaries** via `SharedGeminiQuotaCoordinator` / `RedisDistributedQuotaCoordinator`, falling back cleanly to verified deterministic summaries if provider quota is unavailable.

---

## 7. Performance and Scalability

All production metrics below were measured directly against the deployed Railway service (`https://krikbuzz-live-api-production-c9566244.up.railway.app`) across **three consecutive 50-client benchmarks** ([run 1](backend/tests/production_load_report_run1.json), [run 2](backend/tests/production_load_report_run2.json), [run 3](backend/tests/production_load_report_run3.json)), compared against the pre-optimization baseline ([baseline](backend/tests/production_load_report.json)):

### Verified Production Benchmarks (Single-Instance Railway + Neon + Upstash Redis)

| Metric | Pre-10.4 Baseline | Run 1 | Run 2 | Run 3 |
|---|---|---|---|---|
| **WebSocket Connections** | `50 / 50` | `50 / 50` | `50 / 50` | `50 / 50` |
| **Max Connect Handshake Duration** | `10,795.55 ms` | `3,010.55 ms` (`-72.1%`) | `3,280.30 ms` (`-69.6%`) | `3,188.42 ms` (`-70.5%`) |
| **Expected vs. Received Frames** | `1,000 / 1,000` (`100%`) | `1,000 / 1,000` (`100%`) | `1,000 / 1,000` (`100%`) | `1,000 / 1,000` (`100%`) |
| **Missing / Duplicate / Out-of-Order** | `0 / 0 / 0` | `0 / 0 / 0` | `0 / 0 / 0` | `0 / 0 / 0` |
| **Live Commit-to-Receive Max Latency** | `212.29 ms` | `321.16 ms` | **`405.19 ms`** | `81.20 ms` |
| **Live Deliveries > 1,000 ms** | `0` | `0` | `0` | `0` |
| **Auto Simulator Interval Max** | `2,477.36 ms` | `2,322.17 ms` | `2,368.86 ms` | **`2,437.99 ms`** |
| **10-Client Reconnection Recovery** | `10 / 10` (`100%`) | `10 / 10` (`100%`) | `10 / 10` (`100%`) | `10 / 10` (`100%`) |

- **Combined Across 3 Final Runs:** `3,000 / 3,000` ball frames delivered (`100%`), `0` missing/duplicate/out-of-order frames, `30 / 30` successful client reconnections recovering `>= 10` missed balls each, max live latency **`405.19 ms`** (strictly under the `1,000 ms` target even accounting for `±177–195 ms` HTTP `Date` clock-offset uncertainty), max simulator interval **`2.438 s`** (`< 3.0 s`), and **~70.7% average reduction** in maximum WebSocket handshake duration.
- **Steady-State Live Latency vs. Initial Burst Replay:** After clients finish connecting and batch-paced initial replay (`WS_REPLAY_DB_CONCURRENCY=6`), steady-state 50-client delivery spread across all connected fans was **`32.87–49.18 ms` median** (`<= 405.19 ms` commit-to-receive). The `8.47–8.87 s` maximum multi-client spread on early ramp-up balls reflects clients connecting later in the 3s burst catching up cleanly via DB replay without losing sequence continuity.
- **Production Chat Rate Limiting:** Verified with an 8-request concurrent burst from an authenticated test account — **`5` requests succeeded (`201 Created`) and `3` were rejected (`HTTP 429` with `Retry-After`)**.

### Local Two-Instance Distributed Testing vs. Production Single-Instance
- **Production Railway tests** ran against one live Railway instance connected to Neon PostgreSQL and Upstash Redis (`REDIS_ENABLED=true`).
- **Multi-instance Pub/Sub fanout, shared rate limiting, and lease failover** were additionally verified locally across **two Uvicorn instances** (`ports 8001` & `8002`, `25` clients per instance = `50` clients) connected to live Upstash Redis ([distributed_real_redis_report.json](backend/tests/distributed_real_redis_report.json)): `1,000 / 1,000` frames delivered, `183.46 ms` max latency, `2,250.22 ms` max simulator interval, `2.42%` backend CPU, `0` gaps or duplicates.

### Automated Verification Totals
- **Backend:** `85` unit/integration tests + `test_security.py` passed.
- **Frontend:** `22` unit/controller tests passed (`node --test`), `0` lint warnings/errors (`oxlint`), clean production bundle (`vite build`).

---

## 8. API Documentation

### REST Endpoints

| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/health` | Public | Core service liveness (`{"status":"ok"}`) |
| `GET` | `/api/realtime/health` | Public | Redis Pub/Sub and background simulator readiness |
| `GET` | `/api/realtime/stats` | Admin JWT | Active WS counts, DB pool stats, Redis & replay semaphore diagnostics |
| `POST` | `/api/auth/signup` | Public | Register a new fan account (returns `{token, user}`) |
| `POST` | `/api/auth/login` | Public | Authenticate account with normalized email (returns `{token, user}`) |
| `GET` | `/api/auth/me` | Bearer JWT | Return authenticated user profile |
| `GET` | `/api/auth/admin-check` | Admin JWT | Verify administrator role access |
| `GET` | `/api/matches` | Public | List active match state, scores, run rates, players, and cycle ID |
| `GET` | `/api/matches/{match_id}/balls` | Public | Replay persisted balls (`?since=0`) in ascending `seq` order |
| `POST` | `/api/matches/{match_id}/simulate` | Admin JWT | Manually trigger one transactional delivery |
| `POST` | `/api/matches/{match_id}/predictions` | Bearer JWT | Submit an over prediction (`0-5`, `6-10`, `11+`) |
| `GET` | `/api/matches/{match_id}/predictions` | Bearer JWT | Retrieve authenticated user's prediction history |
| `GET` | `/api/matches/{match_id}/predictions/eligibility` | Bearer JWT | List upcoming eligible overs not yet started or predicted |
| `GET` | `/api/matches/{match_id}/leaderboard` | Public | Paginated live/historical cycle rankings |
| `GET` | `/api/matches/{match_id}/leaderboard/me` | Bearer JWT | Authenticated user's rank, points, accuracy, and counts |
| `GET` | `/api/matches/{match_id}/chat` | Public | Cursor-paginated fan chat history (`limit`, `before_id`, `after_id`) |
| `POST` | `/api/matches/{match_id}/chat` | Bearer JWT | Submit rate-limited, AI-moderated chat message (`HTTP 429` / `422`) |
| `POST` | `/api/matches/{match_id}/ask` | Bearer JWT | Grounded Q&A over live persisted match statistics |
| `GET` | `/api/matches/{match_id}/summary` | Public | Fetch or generate persistent AI/factual innings summary |

### WebSocket Stream

- **`WSS /ws?matchId=demo&since=<seq>`** (Public read stream):
  - Replays missed persisted `ball` frames (`seq > since`), streams live `ball` events with committed `match` snapshots, `commentary_update` upgrades, `leaderboard_update` notifications, `chat_message` broadcasts, `innings_summary` updates, and `heartbeat` frames every 25s.

---

## 9. Project Structure

```text
Krikbuzz-live/
├── backend/
│   ├── alembic/
│   │   ├── versions/                  # Sequential schema migrations (users .. innings_summaries)
│   │   └── env.py
│   ├── app/
│   │   ├── core/                      # Argon2 hashing, JWT helpers, FastAPI auth dependencies
│   │   ├── models/                    # User, Match, Ball, Prediction, ChatMessage, InningsSummary
│   │   ├── realtime/                  # ConnectionManager, RedisEventPublisher, InMemoryEventPublisher
│   │   ├── routers/                   # auth, matches, predictions, leaderboard, chat, ai, ws
│   │   ├── schemas/                   # Pydantic request/response & WebSocket event schemas
│   │   ├── services/                  # Scoring, leaderboard, chat, moderation, Gemini/Groq, commentary
│   │   ├── simulation/                # Cricket rules, rosters, RNG outcome sampler, TX service & worker
│   │   ├── config.py                  # Typed environment settings & validation warnings
│   │   ├── database.py                # Configurable SQLAlchemy engine & connection pooling
│   │   ├── main.py                    # Lifespan, Redis wiring, simulator & AI worker orchestration
│   │   └── seed.py                    # Idempotent demo match seeding
│   ├── tests/                         # Load benchmark scripts, FakeRespRedisServer & JSON reports
│   ├── test_*.py                      # 15 backend unittest suites + security suite
│   ├── Dockerfile
│   ├── railway.json
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── components/                # Scoreboard, BallFeed, PredictionPanel, LiveLeaderboard, FanChat, AskTheMatch
│   │   ├── context/                   # AuthContext & useAuth hook
│   │   ├── hooks/                     # WebSocket, prediction/leaderboard, chat & Ask hooks + controllers
│   │   ├── pages/                     # AuthPage & Dashboard
│   │   ├── services/                  # REST API client (api.js)
│   │   ├── utils/                     # Cricket formatters, WS URL derivation, backoff & unit tests
│   │   ├── App.jsx
│   │   └── index.css                  # Cricket Heritage palette & typography tokens
│   ├── package.json
│   ├── vercel.json
│   └── vite.config.js
├── render.yaml
└── README.md
```

---

## 10. Local Installation (Windows PowerShell)

### Prerequisites
- Python 3.12+
- Node.js 20+
- PostgreSQL database URL (Neon PostgreSQL recommended)
- Optional: Redis URL (`redis://` or Upstash `rediss://`)

### 1. Backend Setup
Reference template: [backend/.env.example](backend/.env.example)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

Copy-Item .env.example .env
# Edit backend\.env with your DATABASE_URL, JWT_SECRET_KEY, and optional API/Redis keys

alembic upgrade head
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 2. Frontend Setup
Reference template: [frontend/.env.example](frontend/.env.example)

Open a second PowerShell terminal:
```powershell
cd frontend
npm install
Copy-Item .env.example .env
npm run dev
```
Visit `http://localhost:5173`.

---

## 11. Environment Variables

### Backend (`backend/.env`)

| Variable | Example / Placeholder | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://user:pass@host/neondb?sslmode=require` | Authoritative PostgreSQL connection string |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `8` / `12` | SQLAlchemy persistent pool & burst overflow connections |
| `WS_REPLAY_DB_CONCURRENCY` | `6` | Max concurrent initial WebSocket replay DB checkouts |
| `JWT_SECRET_KEY` | `<32+_char_random_secret>` | HS256 JWT signing secret |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | Token expiration lifetime |
| `FRONTEND_URL` | `https://your-frontend.vercel.app` | Comma-separated CORS allowed origins |
| `SIMULATOR_ENABLED` | `true` | Enable background T20 `demo` simulator |
| `SIMULATOR_INTERVAL_SECONDS` | `2.0` | Target seconds between automatic deliveries |
| `REDIS_ENABLED` | `false` (`true` in prod) | Enable Redis Pub/Sub, distributed locks & rate limits |
| `REDIS_URL` | `rediss://default:<password>@<host>:<port>` | Redis/Upstash connection URI |
| `REDIS_CHANNEL_PREFIX` | `krikbuzz` | Namespace prefix for Pub/Sub channels & Redis keys |
| `REDIS_TLS_CERT_REQS` | `required` | TLS certificate verification mode |
| `MODERATION_PROVIDER` | `gemini` | Moderation provider (`gemini` or `groq`) |
| `MODERATION_API_KEY` | `<gemini_api_key>` | Moderation & Ask-the-Match API key |
| `MODERATION_MODEL` | `gemini-3.5-flash-lite` | Supported Gemini model for moderation/Q&A/summaries |
| `AI_BALL_COMMENTARY_ENABLED` | `false` (`true` with Groq major moments) | Toggle asynchronous AI commentary generation |
| `COMMENTARY_PROVIDER` | `groq` | Dedicated commentary provider (`gemini`, `groq`, `openai_compatible`) |
| `COMMENTARY_API_KEY` | `<groq_api_key>` | API key for commentary provider |
| `COMMENTARY_MODEL` | `openai/gpt-oss-20b` | Commentary LLM identifier |
| `COMMENTARY_MODE` | `major_moments` | `all`, `key_moments`, `major_moments`, or `off` |
| `COMMENTARY_RPM_LIMIT` | `8` | Per-minute background commentary call limit |
| `COMMENTARY_DAILY_LIMIT` | `90` | Rolling 24-hour background commentary limit (`0` = uncapped) |

### Frontend (`frontend/.env`)

| Variable | Example / Placeholder | Purpose |
|---|---|---|
| `VITE_API_URL` | `https://krikbuzz-live-api-production-c9566244.up.railway.app` | Backend HTTP origin |
| `VITE_WS_URL` | `wss://krikbuzz-live-api-production-c9566244.up.railway.app` | Optional explicit WebSocket origin (auto-derived if omitted) |

---

## 12. Testing

### Backend Unit, Security & Integration Suite
```powershell
cd backend
.\.venv\Scripts\python.exe test_security.py
.\.venv\Scripts\python.exe -m unittest test_auth.py test_models.py test_simulation.py test_match_api.py test_websocket.py test_reliability.py test_predictions.py test_scoring.py test_leaderboard.py test_e2e_phase54.py test_chat.py test_phase7_ai.py test_phase9_distributed.py test_phase10_4_reliability.py test_phase10_5_zero_cost_ai.py -v
```

### Frontend Unit Tests, Lint & Build
```powershell
cd frontend
node --test src/utils/cricket.test.js src/hooks/liveMatchController.test.js src/hooks/predictionLeaderboardController.test.js src/hooks/fanChatController.test.js
npm run lint
npm run build
```

### WebSocket Load & Two-Instance Distributed Benchmarks
```powershell
cd backend

# Isolated 50-client single-server benchmark
.\.venv\Scripts\python.exe tests/load_test_websocket.py --isolated-server --clients 50 --deliveries 20

# Against deployed Railway backend
.\.venv\Scripts\python.exe tests/load_test_websocket.py --url https://krikbuzz-live-api-production-c9566244.up.railway.app --match-id demo --clients 50 --deliveries 20 --reconnect-clients 10 --reconnect-deliveries 10

# Two-instance distributed Redis benchmark (uses configured REDIS_URL with --real-redis)
.\.venv\Scripts\python.exe tests/two_instance_distributed_bench.py --real-redis --clients-per-instance 25 --deliveries 20
```

---

## 13. Security and Reliability

- **Password Security:** Passwords are hashed using Argon2 (`pwdlib` / `argon2-cffi`) with automatic verification timing protection; plaintext passwords and password hashes are never returned in API responses or logs.
- **Stateless Auth & RBAC:** JWT Bearer tokens enforce expiry and strict ASCII digit `sub` validation. `get_current_user` protects fan actions (`401` unauthenticated) while `require_admin` restricts manual simulation and `/api/realtime/stats` (`403` for non-admin accounts).
- **Distributed Rate Limiting:** Chat (`5` requests / `10s`) and Ask the Match (`10` requests / `30s`) use atomic Redis Lua sliding-window scripts (`RedisSlidingWindowRateLimiter`) returning `HTTP 429` with `Retry-After` headers. Moderation-rejected requests still count toward rate-limit quota to prevent provider abuse.
- **Atomic Prediction Locking & Scoring:** Prediction submissions acquire a PostgreSQL `SELECT ... FOR UPDATE` row lock on `matches` and reject predictions after the first delivery (including wides/no-balls) of the target over has committed (`HTTP 409`).
- **Sequence-Based Replay Integrity:** Every committed ball receives a monotonically increasing per-match `seq` enforced by `uq_balls_match_seq`, enabling lossless WebSocket catch-up across innings transitions, cycle resets, and server restarts.
- **AI Safety & Factual Grounding:** Fan chat and Q&A text are wrapped in XML delimiters (`<untrusted_chat_message>` / `<untrusted_fan_question>`) with strict prompt-injection rejection rules. `Ask the Match` validates numeric claims (score and run rate) against persisted database aggregates and falls back cleanly to verified deterministic facts on any discrepancy.

---

## 14. Known Limitations & Hosting Sustainability

- **Free-Tier AI Daily Quotas:** The 2s cricket simulator generates ~`43,200` deliveries/day, whereas free quotas provide `10 RPM / 100 RPD` on Groq (`openai/gpt-oss-20b`) and ~`500 RPD` on Gemini (`gemini-3.5-flash-lite`). Under `COMMENTARY_MODE=major_moments` (`8 RPM / 90 RPD` enforced via Redis), live Groq commentary covers showcase/evaluation windows (~32–40 minutes of peak action per 24h) before automatically dropping to deterministic factual commentary (`commentary_source="fallback"`). Continuous 24/7 per-ball LLM inference requires a paid API tier.
- **Local SLM Infeasibility on Free Containers:** Running quantized local ONNX/CPU models (`135M–1.1B`) alongside FastAPI, SQLAlchemy, and 50 WebSocket tasks risks `OOMKilled` (`500 MB RAM` Railway Free ceiling) or CPU starvation of the 2s simulator loop; therefore no heavy ML runtimes are bundled.
- **Validator Semantic Boundaries:** `validate_ball_commentary(...)` and `_verify_numeric_grounding(...)` catch mismatched scores, overs, run-needed counts, invented fielders/roster players, and premature innings/match endings, but heuristic/regex guards cannot eliminate 100% of arbitrary paraphrased LLM prose inaccuracies.
- **Hosting Sustainability & Single-Replica Production:** Railway Free services sleep after outbound inactivity, so continuous 24/7 demo simulation relies on Railway Trial/Hobby always-on uptime. Multi-instance Pub/Sub was verified across two local Uvicorn servers against live Upstash Redis, while Railway currently serves one active replica under `DB_POOL_SIZE=8` / `DB_MAX_OVERFLOW=12`.

---

## 15. AI Usage Log

Honest log of AI tooling used during development and runtime execution:

| Tool / Model | Role | How Used | Verification & Human Oversight |
|---|---|---|---|
| **Google Antigravity (Gemini Coding Agent)** | Development Assistance | Assisted with FastAPI/React scaffolding, SQLAlchemy/Alembic model authoring, Cricket Heritage UI styling, WebSocket benchmark & reliability scripts, root-cause diagnosis (Cloudflare `User-Agent` 403, GPT-OSS completion budget, commentary hallucinations `seq 26283`/`26290`), and writing [README.md](README.md) / [ARCHITECTURE.md](ARCHITECTURE.md). | All code reviewed, migrated manually against Neon/Upstash, and verified through 85 backend tests, 22 frontend tests, `oxlint`, Vite build, and 3x 50-client Railway benchmarks by the author. |
| **Groq (`openai/gpt-oss-20b`)** | Runtime AI (Commentary) | Asynchronous single-sentence major-moment ball commentary (`8 RPM / 90 RPD` cap), strictly validated against committed delivery snapshots. | Verified live HTTP `200` responses, JSON structure, rate-limit headers, and fallback validation rejection tests. |
| **Google Gemini (`gemini-3.5-flash-lite`)** | Runtime AI (Moderation, Q&A, Summaries) | Real-time fan chat toxicity/prompt-injection moderation, grounded *Ask the Match* responses, and persistent innings summaries. | Verified live `201` allow / `422` abusive rejection, verified AI Q&A grounding, and DB-backed innings summary persistence. |

---

## 16. Author

**Saira Zac Rozan**  
B.Tech Student | Developer | AI/ML Enthusiast
