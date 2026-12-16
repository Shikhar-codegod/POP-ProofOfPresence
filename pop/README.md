# ProofOfPresence (POP)

**POP (ProofOfPresence)** is an edge-AI video analytics platform that verifies student attendance counts and infrastructure compliance at government-funded vocational skilling centres using existing CCTV footage—without storing video centrally or identifying individuals.

---

## Architecture Overview

```text
+-----------------------------------------------------------------------------+
|                         SKILLING CENTRE (LOCAL EDGE)                        |
|                                                                             |
|  [CCTV / Video Clip] ---> [capture.py] ---> [YOLO11nDetector]               |
|                           (1 frame/N s)     ("person" class only)           |
|                                                    |                        |
|                                                    v                        |
|  [HTTP Client + Retry] <--- [Rolling Median & Trainer Exclusion + Quality]  |
|   (client.py)                (counter.py, quality.py)                       |
+--------------------------------------+--------------------------------------+
                                       |
                                       | HTTPS POST /api/v1/readings
                                       | Header: X-Device-Key: <key>
                                       | Body: { centre_id, camera_id,
                                       |         timestamp, raw_count,
                                       |         stable_count, equipment,
                                       |         frame_quality }
                                       v
+-----------------------------------------------------------------------------+
|                           CENTRAL POP PLATFORM                              |
|                                                                             |
|   [FastAPI Backend (port 8000)] <---> [Redis 7]                             |
|     - /api/v1/auth (JWT + RBAC)                                             |
|     - /api/v1/readings (Idempotent insert)                                  |
|     - /api/v1/centres (Dossiers + latest counts)                            |
|               |                                                             |
|               v                                                             |
|   [PostgreSQL 16]                                                           |
|     - users, centres, cameras, device_keys (SHA-256 hashed)                 |
|     - readings (JSONB equipment, unique camera_id + timestamp)              |
|     - sanctioned_inventory, attendance_records                              |
+-----------------------------------------------------------------------------+
```

---

## Privacy Design

POP is architected around **privacy by design**:

- **Only Integer Counts and Quality Scores Leave the Edge Device**: Telemetry sent to the central API consists strictly of aggregated integer counts (`raw_count`, `stable_count`), optional equipment tallies (`equipment`), and a scalar `frame_quality` score in `[0.0, 1.0]`.
- **No Face Recognition or Biometrics**: The YOLO11n detector filters solely for COCO class `0` (`person`). No face detection, face recognition, facial embeddings, or demographic attributes are computed or transmitted.
- **No Central Video Storage**: Raw CCTV frames and video files stay on the local edge gateway and are discarded immediately after frame-level counting in memory.
- **Hashed Edge Credentials**: Device API keys (`X-Device-Key`) are stored exclusively as SHA-256 hashes in PostgreSQL; plaintext keys are revealed only once at provisioning time.

---

## Quickstart: Running Phase 1 End-to-End

### 1. Configure Environment Variables

```bash
cd pop/infra
cp .env.example .env
```

*(Edit `pop/infra/.env` if you want to customize `POSTGRES_PASSWORD` or `SECRET_KEY`.)*

### 2. Start Infrastructure (`postgres`, `redis`, `backend`)

```bash
cd pop/infra
docker compose up -d --build
```

Verify all containers are healthy and API docs are reachable:

```bash
docker compose ps
curl -s http://localhost:8000/health
# Interactive Swagger UI: http://localhost:8000/docs
```

### 3. Run Database Migrations

```bash
cd pop/infra
docker compose exec backend alembic upgrade head
```

### 4. Seed Sample Centres, Users, Attendance History & Device Keys

```bash
cd pop/infra
docker compose exec backend python seed.py
```

The seed script creates:
- **Users**:
  - Admin: `admin@pop.gov.in` / `AdminSecret123!`
  - Inspector: `inspector.verma@gov.in` / `InspectorSecret123!`
  - Viewer: `viewer.sharma@gov.in` / `ViewerSecret123!`
- **5 Skilling Centres** across Haryana, Karnataka, Odisha, Rajasthan, and Uttar Pradesh (including 2 centres with deliberate ghost-attendance mismatches across 14 days of history).
- **Provisioned Camera UUIDs & Plaintext `X-Device-Key` credentials**, printed once to stdout.

Copy one of the printed `centre_id`, `camera_id`, and `X-Device-Key` values into `pop/edge/config.yaml` under the `backend:` section.

### 5. Run the Edge Script on a Sample Video

Install edge dependencies (Python 3.11 recommended):

```bash
cd pop/edge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Generate a deterministic synthetic classroom clip (or supply your own MP4 path):

```bash
python ../ml/generate_test_video.py --output ../ml/sample_classroom.mp4 --duration 14
```

Run the edge counting pipeline and post live readings to the backend:

```bash
# Live ingestion mode (posts readings to http://localhost:8000/api/v1/readings)
python run_edge.py --config config.yaml --video ../ml/sample_classroom.mp4 --save-video

# Or offline mode (writes CSV, timeline plot, and annotated video without posting)
# python run_edge.py --config config.yaml --video ../ml/sample_classroom.mp4 --no-post --save-video
```

Artifacts produced in `pop/edge/output/`:
- `readings.csv`: Per-frame timestamps, raw counts, stable median counts, and quality scores.
- `count_timeline.png`: Matplotlib chart comparing raw vs. stable median counts.
- `annotated_detection.mp4` (when `--save-video` is passed): Preview clip with bounding boxes and trainer exclusion zone.

### 6. Query `GET /api/v1/centres/{id}` with `curl`

Authenticate as the seeded inspector to obtain a Bearer JWT, then inspect a centre dossier (for example, PMKK Gurugram `a1000000-0000-4000-8000-000000000001`):

```bash
# 1. Obtain JWT access token
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "inspector.verma@gov.in", "password": "InspectorSecret123!"}' \
  | python3 -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

# 2. Fetch centre dossier including latest observed camera reading
curl -s http://localhost:8000/api/v1/centres/a1000000-0000-4000-8000-000000000001 \
  -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

---

## Accuracy Evaluation (`evaluate.py`)

Compare the edge pipeline's `stable_count` predictions against annotated ground truth (`pop/ml/ground_truth_template.csv`):

```bash
cd pop/edge
python evaluate.py \
  --predictions output/readings.csv \
  --ground-truth ../ml/ground_truth_template.csv \
  --video-id sample_classroom_01 \
  --output-markdown output/evaluation_report.md
```

This prints overall **MAE**, **within-$\pm 1$ percentage**, and a **per-scenario breakdown**, and writes the Markdown table to `output/evaluation_report.md`.

---

## Tests & Linting

Run Ruff and Pytest suites from the repository root (`pop/` parent or passing `-c pop/pyproject.toml`):

```bash
# 1. Lint check
ruff check --config pop/pyproject.toml pop/backend pop/edge

# 2. Edge unit tests (rolling median, trainer exclusion, quality, evaluation)
pytest -c pop/pyproject.toml pop/edge/tests -v

# 3. Backend API tests (requires running PostgreSQL instance)
export DATABASE_URL="postgresql+asyncpg://pop_user:pop_password@localhost:5432/pop_db"
export SECRET_KEY="test_secret_key_local_only"
pytest -c pop/pyproject.toml pop/backend/tests -v
```

---

## Repository Structure

```text
pop/
  edge/               # Edge inference pipeline (capture, YOLO11n detector, counter, quality, client, evaluate)
  backend/            # FastAPI application, SQLAlchemy 2.0 models, Alembic migrations, seed.py, API tests
  frontend/           # Reserved placeholder for Phase 2 React dashboard
  ml/                 # Ground truth CSV template & synthetic CCTV test video generator
  infra/              # Docker Compose stack (PostgreSQL 16, Redis 7, Backend) & .env.example
  docs/               # API Contract specification (docs/api-contract.md)
  .github/workflows/  # GitHub Actions CI workflow (ruff + backend/edge pytest)
  pyproject.toml      # Shared ruff and pytest-asyncio configuration
  LICENSE             # Apache 2.0 License
```

---

## 🚀 Quickstart & Verification

Detailed instructions for Phase 1 Step 1 through Step 10 are documented in `docs/api-contract.md`.

### Phase 2 (Module 2.1): Camera Coverage & Inferred Session Aggregation
- Cameras carry `coverage_type` (`unknown` by default, `separate`, or `overlapping`) and `coverage_zone` via additive migration `0002_camera_coverage_metadata`.
- `app/services/aggregation_service.py` groups readings deterministically using timestamp-batched **inferred sessions** (configurable 30-min inactivity gap, 90-min max duration, and 120-sec boundary grace) and refuses to guess centre-wide counts when coverage is `UNKNOWN` or cameras are missing (`INCOMPLETE`).
- Read-only check on existing Gurugram records: `python verify_gurugram_readonly.py`.

### Phase 2 (Module 2.6): Reliable Edge Delivery & Offline Reading Recovery
- **SQLite Persistent Spool (`edge/offline_queue.py`)**: Edge frames are persisted into an on-device SQLite WAL queue (`edge/output/edge_spool.db` by default, configurable in `edge/config.yaml`) with status tracking (`PENDING`, `SENT`, `FAILED`), local `reading_uid`, retry counters, and exact frozen `payload_json` (preserving Module 2.5A `schema_version: "2.0"` equipment telemetry and original UTC timestamps).
- **Non-Blocking Delivery Worker (`edge/delivery.py`)**: The YOLO detection loop in `edge/run_edge.py` only performs fast, thread-safe local SQLite inserts and never blocks waiting on network I/O or retry backoff.
- **Controlled Retry Strategy**:
  - Transient errors (`ConnectionError`, `Timeout`, HTTP `5xx`, `408`, `429`) remain `PENDING` and retry using capped exponential backoff (`initial_backoff_sec * backoff_factor^(attempt-1)` up to `max_backoff_sec`, default `60s`).
  - Permanent client errors (`400`, `401`, `403`, `404`, `422`) halt automatic retries and move the entry to `FAILED` while preserving its original payload for inspection and manual recovery (`--retry-failed`) after fixing the underlying config/credentials.
- **Duplicate Prevention**: Retries send the exact frozen JSON payload (`camera_id` and original `timestamp`) and reuse the backend's PostgreSQL unique constraint `uq_readings_camera_timestamp` on `(camera_id, timestamp)` (returning HTTP `200 OK` on repeat delivery after an uncertain/dropped HTTP response).
- **Queue Limits, Recovery & Diagnostics**:
  - Enforces `max_queue_size` (default `10000`), emits warnings at `warning_threshold_ratio` (default `80%`), and refuses new entries without overwriting or silently deleting existing `PENDING` readings when full.
  - On startup, `EdgeDeliveryWorker` automatically resumes due `PENDING` readings oldest-first; corrupted SQLite rows are quarantined to `FAILED` without blocking healthy deliveries.
  - CLI diagnostics (never exposes `device_key`): `python edge/run_edge.py --queue-status`, `--drain-queue`, and `--retry-failed`.
- **Known Limitations**:
  - Single-second timestamp formatting (`%Y-%m-%dT%H:%M:%SZ`) means sampling intervals below `1.0s` could collide on `(camera_id, timestamp)` idempotency; keep `sampling.interval_sec >= 1.0`.
  - Delivered `SENT` rows remain in SQLite until external/future retention pruning; overflow only counts `PENDING` rows so delivered history never blocks new offline buffering.
  - Default `edge/config.yaml` points `backend.url` to `http://pop_backend:8000/api/v1/readings` (Docker network); override to `http://localhost:8000/api/v1/readings` when running the edge client directly on the Windows host.

### Phase 2 (Module 2.7): Celery Background Processing & Beat Schedules
- **Architecture (`backend/workers/celery_app.py`, `backend/workers/db.py`, `backend/workers/tasks.py`)**:
  - Uses existing Redis (`redis://redis:6379/0` as Celery broker, `/1` as result backend) with JSON serialization, UTC timestamps, `task_track_started=True`, and `NullPool` per-task async DB engine disposal so workers never leak connections across event loops.
- **Tasks**:
  - `workers.evaluate_attendance`: Runs existing Module 2.2 `evaluate_centre_attendance` for a `(centre_id, as_of_date, lookback_days)`.
  - `workers.evaluate_inventory`: Runs existing Module 2.5C `evaluate_centre_inventory` for a `(centre_id, audit_date)`.
  - `workers.evaluate_hourly_centres` (Beat: `minute=CELERY_HOURLY_MINUTE`, default `:05` UTC): Evaluates active centres with telemetry on the current UTC day (or ingested within 2h), skipping idle centres and guarding against overlapping Beat runs via advisory Redis slot locks + `uq_flags_active_dedup`.
  - `workers.evaluate_daily_centres` (Beat: `hour=CELERY_DAILY_HOUR_UTC, minute=CELERY_DAILY_MINUTE_UTC`, default `01:05 UTC`): Performs end-of-UTC-day attendance & inventory rollup for yesterday UTC (`today_utc - 1 day`), never evaluating future dates.
- **Failure & Retry Policy**:
  - Permanent errors (`4xx` HTTP errors, bad UUIDs, future dates) transition immediately to `FAILURE` without retrying.
  - Transient DB/network/`5xx` errors retry with capped exponential backoff (`30s * 2^retry`, capped at `CELERY_RETRY_BACKOFF_MAX_SEC`, max `CELERY_MAX_RETRIES=3`).
- **Docker Compose Commands (from `pop/infra`)**:
  - Build & start worker + beat alongside backend/redis/postgres: `docker compose up -d --build backend celery_worker celery_beat`
  - Standalone worker inside backend container: `docker exec pop_backend celery -A workers.celery_app:celery_app worker --loglevel=info`
  - Standalone Beat scheduler: `docker exec pop_backend celery -A workers.celery_app:celery_app beat --loglevel=info --schedule=/tmp/celerybeat-schedule`
  - Run isolated tests (`pop_test_db`): `docker exec pop_backend pytest tests/test_celery_tasks.py -v`

### Phase 2 (Module 2.8): Centre Compliance Score & Risk Ranking
- **Service (`backend/app/services/compliance_service.py`)**:
  - Read-only deterministic `0–100` scoring formula starting from `100.0` minus deductions for active unresolved flags (`OPEN`, `ASSIGNED`, `CONFIRMED`), deduplicated cleanly per centre using `(centre_id, flag_type, COALESCE(camera_id, 00000000-0000-0000-0000-000000000000))` matching `uq_flags_active_dedup`, and clamped at `0.0`.
  - Configurable base severity weights (`HIGH=30.0`, `MEDIUM=15.0`, `LOW=5.0`) multiplied by recency multipliers (`0–7d: 1.00`, `8–30d: 0.75`, `>30d: 0.50` floor).
  - Closed flags (`RESOLVED`, `FALSE_POSITIVE`) are excluded (`0` deduction). Missing or `UNKNOWN` camera coverage never lowers the numeric score, receives `risk_level = INSUFFICIENT_EVIDENCE` (never mislabelled `LOW_RISK`), and is surfaced transparently via `evidence_status` (`VERIFIED_EVIDENCE_PRESENT`, `UNVERIFIED_COVERAGE`, `NO_EVIDENCE`).
- **Endpoints (`admin`, `inspector`, `viewer`, read-only)**:
  - `GET /api/v1/centres/compliance`: Filterable (`state`, `is_active`) and sortable (`sort_order=asc|desc`, separating `INSUFFICIENT_EVIDENCE` from verified `LOW_RISK` centres).
  - `GET /api/v1/centres/{id}/compliance`: Individual centre score breakdown and contributing flag penalties.
  - Scoring is an advisory triage signal for human inspection, not a fraud prediction.

### Phase 2 (Module 2.9): Camera Health & Anti-Tampering Detection
- **Edge Analyzer (`edge/camera_health.py`)**: Computes frame brightness, Laplacian sharpness/blur, dark-pixel ratio, uniform obstruction texture checks, lighting-tolerant zero-mean NCC scene divergence, periodic multi-frame dHash loop suspicion (ignoring static classrooms), and `FEED_UNAVAILABLE` events—without uploading images or performing face/identity tracking. Queues all health payloads through `edge/offline_queue.py` (`EdgeDeliveryWorker`) for outage/restart resilience. Live RTSP stream handling remains explicitly out-of-scope/unverified.
- **Persistence & Additive Migrations**: `0005_camera_health` and `0006_camera_telemetry_timestamp` add nullable `cameras.last_telemetry_at` (edge-device heartbeat), `cameras.last_seen_at` (last captured frame), and table `camera_health_observations` with `(camera_id, timestamp)` idempotency.
- **Signals & Lifecycle**: Stale device telemetry beyond `CAMERA_OFFLINE_STALE_MINUTES` (`30m`) + `CAMERA_OFFLINE_GRACE_MINUTES` (`15m`) raises `CAMERA_OFFLINE` (`MEDIUM`), whereas an online device reporting `>= 3` consecutive unavailable frames raises `CAMERA_FEED_UNAVAILABLE` (`MEDIUM`) without falsely marking the edge device `OFFLINE`. Visual tamper checks (`CAMERA_BLACK_FRAME`, `CAMERA_BLURRED`, `CAMERA_OBSTRUCTED`, `CAMERA_SCENE_CHANGED`, `CAMERA_LOOP_SUSPECTED`) and connectivity flags reuse `flags` / `flag_audit_logs` (`uq_flags_active_dedup`), never auto-resolve on healthy frames, and follow Module 2.3 lifecycle APIs.
- **Endpoints & Celery**: `POST /api/v1/camera-health` (`X-Device-Key`), `GET /api/v1/centres/{id}/camera-health`, `GET /api/v1/cameras/{camera_id}/health`, `POST /api/v1/centres/{id}/camera-health/evaluate` (`async_mode` option), plus Celery `workers.evaluate_camera_health` and Beat `workers.evaluate_all_camera_health`.

## Roadmap

- **Phase 1 (Current)**: Edge YOLO11n counting pipeline, FastAPI ingestion/query API, PostgreSQL + Alembic schema, JWT & `X-Device-Key` auth, seed data, accuracy benchmark, and CI test suite.
- **Phase 2+**: Attendance discrepancy flags, equipment compliance audits, Celery background jobs, offline edge SQLite spool buffer, and the React inspector dashboard. Implementation details and current module capabilities are documented above.
