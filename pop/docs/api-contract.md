# ProofOfPresence (POP) — API Contract Specification

**Version:** 1.0.0 (Phase 1)  
**Base URL:** `/api/v1`  
**Protocol:** HTTPS / JSON  

---

## 1. Architectural & Privacy Principles

1. **Strict Privacy Boundary**: The POP API accepts numeric and qualitative edge telemetry only. No facial images, raw video frames, biometric encodings, or identifying markers are accepted or persisted.
2. **Standard Identifiers**: All resources are identified by standard RFC 4122 **UUID v4** strings (e.g. `3fa85f64-5717-4562-b3fc-2c963f66afa6`).
3. **Timestamp Standard**: All timestamps must be in **UTC** formatted according to ISO 8601 / RFC 3339 with an explicit `Z` or `+00:00` suffix (e.g., `2026-10-27T12:00:00Z`). Timestamps skewed more than 5 minutes into the future are rejected.
4. **Authentication Headers**:
   - **User Sessions (Inspectors, Admins, Viewers)**:
     ```http
     Authorization: Bearer <jwt_access_token>
     ```
   - **Edge Devices (CCTV gateways / field micro-PCs)**:
     ```http
     X-Device-Key: <plaintext_device_key>
     ```
     The backend computes the SHA-256 hash of the header value and compares it against active, registered device credentials.

---

## 2. Standard Error Format

All error responses return HTTP status codes in the 4xx or 5xx range with a structured JSON body:

```json
{
  "error": {
    "code": "INVALID_CREDENTIALS",
    "message": "Incorrect email or password provided.",
    "details": null
  }
}
```

### Standard Error Codes
| HTTP Status | Error Code | Description |
|:---|:---|:---|
| 400 | `BAD_REQUEST` | Malformed JSON or schema validation failure |
| 400 | `TIMESTAMP_FUTURE` | Timestamp is unrealistically in the future |
| 401 | `UNAUTHORIZED` | Missing, malformed, or expired JWT / Device key |
| 403 | `FORBIDDEN` | Authenticated user lacks required role permissions |
| 404 | `NOT_FOUND` | Target resource does not exist |
| 422 | `VALIDATION_ERROR` | Pydantic request body validation error |
| 500 | `INTERNAL_SERVER_ERROR`| Unhandled server exception |

---

## 3. Authentication Endpoints

### 3.1 User Login (`POST /api/v1/auth/login`)
Authenticates an administrator, state inspector, or viewer.

- **Access**: Public
- **Request Headers**: `Content-Type: application/json`
- **Request Body**:
  ```json
  {
    "email": "inspector.verma@gov.in",
    "password": "SecurePassword123!"
  }
  ```
- **Response (200 OK)**:
  ```json
  {
    "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    "token_type": "bearer",
    "expires_in": 3600,
    "user": {
      "id": "c1f7a0b5-716d-495e-993d-4c3d3ef0c78a",
      "email": "inspector.verma@gov.in",
      "role": "inspector"
    }
  }
  ```
- **Error (401 Unauthorized)**:
  ```json
  {
    "error": {
      "code": "INVALID_CREDENTIALS",
      "message": "Incorrect email or password."
    }
  }
  ```

---

### 3.2 Refresh Access Token (`POST /api/v1/auth/refresh`)
Issues a fresh short-lived access token using a valid refresh token.

- **Access**: Public (requires valid refresh token in body)
- **Request Headers**: `Content-Type: application/json`
- **Request Body**:
  ```json
  {
    "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
  }
  ```
- **Response (200 OK)**:
  ```json
  {
    "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    "token_type": "bearer",
    "expires_in": 3600
  }
  ```
- **Error (401 Unauthorized)**:
  ```json
  {
    "error": {
      "code": "INVALID_REFRESH_TOKEN",
      "message": "The refresh token is invalid or has expired."
    }
  }
  ```

---

## 4. Edge Telemetry Endpoints

### 4.1 Ingest Edge Reading (`POST /api/v1/readings`)
Receives aggregated person counts and camera metrics from edge devices.

- **Access**: Edge Device only (Requires `X-Device-Key` header)
- **Idempotency Guarantee**: Unique constraint on `(camera_id, timestamp)`. If a duplicate reading is sent (e.g. following network retries), the API returns `200 OK` with the existing persisted reading rather than a conflict error.
- **Request Headers**:
  ```http
  Content-Type: application/json
  X-Device-Key: devkey_9a8b7c6d5e4f3a2b1c0d
  ```
- **Request Body**:
  ```json
  {
    "centre_id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
    "camera_id": "7b68b812-4f35-43a1-9bb4-6db3227a9228",
    "timestamp": "2026-10-27T12:00:00Z",
    "raw_count": 24,
    "stable_count": 22,
    "equipment": {
      "desktops_active": 18,
      "sewing_machines": 0
    },
    "frame_quality": 0.87
  }
  ```
- **Field Constraints**:
  - `centre_id`: UUID (required, must exist in DB)
  - `camera_id`: UUID (required, must exist and match device authorization)
  - `timestamp`: UTC ISO 8601 string (required, cannot be > 5 minutes in future)
  - `raw_count`: Integer $\ge 0$ (required)
  - `stable_count`: Integer $\ge 0$ (required, median filtered)
  - `equipment`: Optional JSON object (defaults to `{}`). Accepts **both**:
    1. **Structured v2.0 payload (Module 2.5B)**: `{ "schema_version": "2.0", "model_name": "...", "model_version": "...", "confidence_threshold": 0.45, "low_confidence_floor": 0.25, "duplicates_suppressed": 0, "observations": { "<raw_class>": { "coco_class_id": 56, "count": 12, "raw_count": 12, "mean_confidence": 0.74, "min_confidence": 0.51, "low_confidence_count": 0, "detection_status": "DETECTED_CONFIDENT" } } }`. Preserves raw detection class names (`chair`, `tv`, `laptop`) and enforces confidence consistency.
    2. **Legacy flat map**: `{ "<key>": <non_negative_int> }` (e.g. `{"workstations_active": 14}`). Missing confidence metadata is never synthesized and will remain `UNVERIFIED` in downstream audits.
  - `frame_quality`: Float $0.0 \le q \le 1.0$ (required, composite score from normalized brightness and blur variance)
- **Response (201 Created or 200 OK for idempotent duplicate)**:
  ```json
  {
    "id": "e4b373cf-6752-4735-a6e3-5120a1ce2477",
    "centre_id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
    "camera_id": "7b68b812-4f35-43a1-9bb4-6db3227a9228",
    "timestamp": "2026-10-27T12:00:00Z",
    "raw_count": 24,
    "stable_count": 22,
    "equipment": {
      "desktops_active": 18,
      "sewing_machines": 0
    },
    "frame_quality": 0.87,
    "created_at": "2026-10-27T12:00:01.124Z"
  }
  ```

---

## 5. Centre & Inspection Endpoints

### 5.1 List All Centres (`GET /api/v1/centres`)
Retrieves list of accredited skilling centres with basic metadata and latest recorded headcount.

- **Access**: User JWT (`admin`, `inspector`, or `viewer`)
- **Query Parameters**:
  - `state` (optional string): Filter by Indian state / UT (e.g. `"Haryana"`, `"Karnataka"`)
  - `is_active` (optional bool): Filter active centres (default `true`)
  - `limit` (optional int, default `50`)
  - `offset` (optional int, default `0`)
- **Response (200 OK)**:
  ```json
  {
    "items": [
      {
        "id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
        "name": "Pradhan Mantri Kaushal Kendra (PMKK) - Gurugram",
        "code": "HR-GGN-0104",
        "state": "Haryana",
        "district": "Gurugram",
        "latitude": 28.4595,
        "longitude": 77.0266,
        "is_active": true,
        "camera_count": 2,
        "latest_reading": {
          "camera_id": "7b68b812-4f35-43a1-9bb4-6db3227a9228",
          "timestamp": "2026-10-27T11:58:00Z",
          "stable_count": 22,
          "frame_quality": 0.87
        }
      }
    ],
    "total": 1
  }
  ```

---

### 5.2 Get Centre Details (`GET /api/v1/centres/{id}`)
Retrieves comprehensive centre dossier, including associated cameras, sanctioned inventory, official attendance figures, and latest readings per camera.

- **Access**: User JWT (`admin`, `inspector`, or `viewer`)
- **Path Parameter**: `id` (UUID)
- **Response (200 OK)**:
  ```json
  {
    "id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
    "name": "Pradhan Mantri Kaushal Kendra (PMKK) - Gurugram",
    "code": "HR-GGN-0104",
    "state": "Haryana",
    "district": "Gurugram",
    "latitude": 28.4595,
    "longitude": 77.0266,
    "is_active": true,
    "created_at": "2026-01-15T09:00:00Z",
    "cameras": [
      {
        "id": "7b68b812-4f35-43a1-9bb4-6db3227a9228",
        "name": "Lab 1 - IT & Networking",
        "rtsp_url": "rtsp://edge-gateway.local:554/live/ch1",
        "location_description": "First floor training lab, wide angle lens",
        "is_active": true,
        "coverage_type": "unknown",
        "coverage_zone": null,
        "latest_reading": {
          "timestamp": "2026-10-27T11:58:00Z",
          "raw_count": 24,
          "stable_count": 22,
          "equipment": {
            "desktops_active": 18
          },
          "frame_quality": 0.87
        }
      }
    ],
    "sanctioned_inventory": [
      {
        "id": "90e10b1d-2856-42bb-98f9-d6e0dbbb931a",
        "item_type": "computer_desktop",
        "sanctioned_quantity": 25,
        "last_verified_at": "2026-10-20T10:00:00Z"
      }
    ],
    "latest_official_attendance": {
      "date": "2026-10-27",
      "enrolled_count": 30,
      "official_present_count": 28,
      "source": "manual_biometric_portal"
    }
  }
  ```

---

## 6. Phase 2 Extensions & Placeholder Contracts

### 6.0 Camera Coverage & Inferred Session Rules (Module 2.1)
- Every camera includes `coverage_type` (`unknown` | `separate` | `overlapping`) and `coverage_zone` (`string | null`).
- New and existing cameras default to `unknown` until physically verified.
- Centre-wide attendance aggregation (`aggregation_service.py`) returns explicit `UNVERIFIED` when any active camera has `unknown` coverage, and `INCOMPLETE` when a verified active camera has no readings in an inferred session window (missing readings are never treated as zero).
- Because telemetry has no batch timetable or `session_id`, activity windows are grouped as **inferred sessions** using configurable gap (`SESSION_GAP_MINUTES=30`), max-duration (`SESSION_MAX_DURATION_MINUTES=90`), and boundary-grace (`SESSION_BOUNDARY_GRACE_SECONDS=120`) rules.

The following placeholder shapes define extension endpoints for remaining Phase 2 modules:

### 6.1 Anomaly & Discrepancy Flags (`GET /api/v1/centres/{id}/flags` — Implemented in Module 2.2)
Returns persisted audit flags for a centre (read-only query; authenticated `admin`, `inspector`, or `viewer` JWT required; returns `404 CENTRE_NOT_FOUND` if the centre does not exist).

- **Detection Rule**: Triggered explicitly via `rule_engine.evaluate_centre_attendance(...)` when observed attendance across **$\ge 3$ consecutive `VERIFIED` inferred sessions** falls strictly below **$70\%$** of the same date's `AttendanceRecord.official_present_count`.
- **Safety & Deduplication**:
  - `UNVERIFIED` (`UNKNOWN` coverage) and `INCOMPLETE` (missing camera) sessions are ignored and never counted as zero.
  - Compliant `VERIFIED` sessions ($\ge 70\%$) reset the active violation streak.
  - At most one active flag (`OPEN`, `ASSIGNED`, or `CONFIRMED`) may exist per `(centre_id, flag_type, camera_id)` via PostgreSQL partial unique index `uq_flags_active_dedup`.
  - `official_count` and `observed_count` always come from the same anchor date; `description` lists all qualifying session comparisons.

```json
{
  "centre_id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
  "flags": [
    {
      "id": "flag_01j7b8d0e...",
      "flag_type": "GHOST_ATTENDANCE_MISMATCH",
      "severity": "HIGH",
      "description": "Official portal reports 28 present, but CCTV edge median observes max 12 present (57% discrepancy).",
      "date": "2026-10-27",
      "official_count": 28,
      "observed_count": 12,
      "status": "OPEN",
      "created_at": "2026-10-27T12:05:00Z"
    }
  ]
}
```

### 6.1.1 Flag Lifecycle & Audit History Endpoints (Implemented in Module 2.3)
- `GET /api/v1/flags` (`admin`, `inspector`, `viewer`): List and filter flags across centres by `centre_id`, `status`, `severity`, `flag_type`, `assigned_to_id`, `limit`, and `offset`.
- `GET /api/v1/flags/{flag_id}` (`admin`, `inspector`, `viewer`): Retrieve full flag details alongside chronological `audit_logs`.
- `POST /api/v1/flags/{flag_id}/assign` (`admin`, `inspector`): Assign or reassign an `OPEN`/`ASSIGNED` flag to an active `admin` or `inspector` (`{ "assignee_user_id": UUID, "note"?: string }`).
- `POST /api/v1/flags/{flag_id}/confirm` (`admin`, `inspector`): Transition `OPEN`/`ASSIGNED` $\rightarrow$ `CONFIRMED` (`{ "note"?: string }`).
- `POST /api/v1/flags/{flag_id}/false-positive` (`admin`, `inspector`): Close active flag as `FALSE_POSITIVE` (`{ "note": string }` required, trimmed min length 5; whitespace-only returns 422).
- `POST /api/v1/flags/{flag_id}/resolve` (`admin`, `inspector`): Close active flag as `RESOLVED` (`{ "note": string }` required, trimmed min length 5; whitespace-only returns 422).
- All status transitions lock the target `flags` row via `SELECT ... FOR UPDATE` and insert an immutable `flag_audit_logs` record inside the same database transaction. Closed flags (`FALSE_POSITIVE`, `RESOLVED`) cannot transition again (`400 INVALID_STATUS_TRANSITION`).

### 6.2 Equipment & Infrastructure Verification (Implemented in Module 2.5C)
- `GET /api/v1/centres/{id}/inventory-audit` (`admin`, `inspector`, `viewer`, optional `?audit_date=YYYY-MM-DD`): Strictly read-only advisory inventory audit (never creates, updates, or closes flags).
  - Supports exact matching raw COCO classes (`chair`, `tv`, `laptop`) without mapping `tv`/`laptop` to `desktop_computer`. Unsupported vocational categories and legacy flat readings stay `UNVERIFIED`.
  - Applies configurable defaults (`frame_quality >= 0.45`, `confidence >= 0.45`, `stale_hours = 24`, `compliance_threshold = 0.85`, median per camera).
  - `UNKNOWN` or `OVERLAPPING` camera coverage returns `UNVERIFIED`; missing/stale required `SEPARATE` camera readings return `INCOMPLETE`; `NONE_DETECTED` returns `UNVERIFIED`.
- `POST /api/v1/centres/{id}/inventory-audit/evaluate` (`admin`, `inspector`, optional `?audit_date=YYYY-MM-DD`): Explicit evaluation trigger creating/refreshing one deduplicated `MEDIUM` `INVENTORY_POTENTIAL_MISMATCH` flag per centre from eligible `POTENTIAL_MISMATCH` items (`official_count` = sum of sanctioned quantities, `observed_count` = sum of observed quantities across eligible mismatched items).

```json
{
  "centre_id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
  "audit_date": "2026-12-14",
  "overall_status": "POTENTIAL_MISMATCH",
  "coverage_verified": true,
  "representative_method": "median",
  "disclaimer": "Inventory audit results are advisory evidence for human review (camera blind spots, occlusion, and COCO visual proxy limits apply) and are not proof of missing assets or fraud.",
  "items": [
    {
      "item_type": "tv",
      "sanctioned_quantity": 20,
      "detected_active_quantity": 12,
      "compliance_ratio": 0.6,
      "confidence_mean": 0.81,
      "status": "POTENTIAL_MISMATCH",
      "reason": "Observed median 12 vs sanctioned 20 (60.0% compliance, potential discrepancy 8, below advisory 85% threshold). Requires human verification of camera FOV and occlusion."
    }
  ]
}
```

### 6.3 Admin Official Attendance CSV Import & Audit History (Implemented in Module 2.4)
- `POST /api/v1/attendance/import` (`admin` only): Uploads UTF-8 CSV (`centre_code`, `date`, `enrolled_count`, `official_present_count`, optional `source`). Supports `trigger_evaluation` (default `true`) and `strict` (default `false`).
  - Re-imports upsert existing `attendance_records` via `(centre_id, date)` uniqueness; intra-file duplicates and `official_present_count > enrolled_count` fail row validation.
  - Transaction 1 commits valid attendance records + initial `attendance_imports` row before Transaction 2 evaluates each affected `(centre_id, date)` (including unchanged records for retry recovery) inside isolated savepoints, reporting `status` separately from `evaluation_status` (`SUCCEEDED`, `PARTIAL_FAILURE`, `FAILED`, `SKIPPED`, `NOT_RUN`).
  - Under `strict=true`, any row validation error rolls back all `attendance_records` changes and persists a `FAILED` `attendance_imports` audit row in an independent transaction before returning `400 CSV_VALIDATION_FAILED`.
- `GET /api/v1/attendance/imports` (`admin` only): Paginated audit history of CSV uploads, errors, and evaluation diagnostics.

### 6.4 Reliable Edge Delivery & Offline SQLite Queue (Implemented in Module 2.6)
- **Local Spool & Non-Blocking Worker (`edge/offline_queue.py`, `edge/delivery.py`)**:
  - `run_edge.py` enqueues readings into a local SQLite WAL database (`edge/output/edge_spool.db` by default, configured via `offline_queue.db_path` in `edge/config.yaml`), decoupling YOLO inference from network stalls.
  - Each queued entry stores a local `reading_uid`, `status` (`PENDING`, `SENT`, `FAILED`), retry metadata, and the exact frozen JSON payload (including `schema_version: "2.0"` equipment telemetry and original UTC `timestamp`).
- **Retry & Error Classification (`edge/client.py`)**:
  - Transient failures (`ConnectionError`, `Timeout`, HTTP `5xx`, `408`, `429`) remain `PENDING` and retry with capped exponential backoff (`max_backoff_sec: 60.0` default).
  - Permanent failures (`400`, `401`, `403`, `404`, `422`) stop automatic retries and transition to `FAILED`, keeping the original payload intact for manual recovery (`python edge/run_edge.py --retry-failed`) once configuration or `X-Device-Key` issues are fixed.
- **Duplicate Prevention & Restart Recovery**:
  - Reuses existing backend idempotency on `POST /api/v1/readings` (`uq_readings_camera_timestamp` on `(camera_id, timestamp)`). Preserving the frozen payload & original timestamp guarantees retries after uncertain/lost responses return `200 OK` without inserting duplicate rows.
  - On restart, `EdgeDeliveryWorker.start()` loads and resumes all due `PENDING` readings oldest-first; corrupted SQLite rows are quarantined to `FAILED` without interrupting valid rows.
- **Capacity Safety, Observability & Known Limitations**:
  - Enforces `max_queue_size` (default `10000`) on `PENDING` backlog, warns at `80%` (`warning_threshold_ratio: 0.80`), and refuses overflow rather than overwriting or silently dropping pending readings.
  - `--queue-status` prints JSON diagnostics (`pending_count`, `sent_count`, `failed_count`, `retry_attempts`, `oldest_pending_timestamp`, `last_successful_delivery_at`) without exposing `X-Device-Key`.
  - Known limitation: UTC second granularity (`%Y-%m-%dT%H:%M:%SZ`) requires `sampling.interval_sec >= 1.0` to avoid per-second `(camera_id, timestamp)` collisions.

### 6.5 Celery Asynchronous Evaluations & Task Status (Implemented in Module 2.7)
- **Async Centre Attendance Evaluation (`POST /api/v1/centres/{id}/attendance/evaluate`)** (`admin`, `inspector`):
  - Validates centre existence and non-future optional `as_of_date`, enqueues `workers.evaluate_attendance` on Redis/Celery, and returns HTTP `202 Accepted` (`TaskQueuedResponse` with `task_id` and `status_url`).
- **Inventory Evaluation Async Option (`POST /api/v1/centres/{id}/inventory-audit/evaluate?async_mode=true`)** (`admin`, `inspector`):
  - Default `async_mode=false` preserves the synchronous Module 2.5C `InventoryEvaluationResponse` (HTTP `200`). Passing `async_mode=true` enqueues `workers.evaluate_inventory` and returns HTTP `202 Accepted` (`TaskQueuedResponse`).
- **CSV Import Async Option (`POST /api/v1/attendance/import?async_evaluation=true`)** (`admin`):
  - Default `async_evaluation=false` preserves Module 2.4 synchronous Transaction 2 savepoint evaluation. Passing `async_evaluation=true` (with `trigger_evaluation=true`) commits Transaction 1 attendance rows and enqueues Celery `workers.evaluate_attendance` tasks (`evaluation_status="QUEUED"`, returning `evaluation_task_ids`).
- **Read-Only Task Status Inspection (`GET /api/v1/tasks/{task_id}`)** (`admin`, `inspector`, `viewer`):
  - Strictly read-only endpoint querying Celery's Redis result backend (`AsyncResult`) to distinguish `PENDING`, `STARTED`, `RETRY`, `SUCCESS`, and `FAILURE` with sanitized error strings (no secrets or full tracebacks).
- **Scheduled Celery Beat Tasks (`workers/celery_app.py`)**:
  - `pop-hourly-centre-evaluations` (`workers.evaluate_hourly_centres`): Runs hourly at UTC minute `CELERY_HOURLY_MINUTE` (`5` default); skips idle centres without recent telemetry on `today_utc`.
  - `pop-daily-centre-evaluations` (`workers.evaluate_daily_centres`): Runs daily at `CELERY_DAILY_HOUR_UTC:CELERY_DAILY_MINUTE_UTC` (`01:05 UTC` default) for `yesterday_utc`, catching delayed edge readings or late CSV uploads without evaluating future dates.

### 6.6 Centre Compliance Score & Risk Ranking (Implemented in Module 2.8)
- **Scoring Formula (`app/services/compliance_service.py`, configurable in `Settings`)**:
  - Starts from baseline `100.0` (no active concerns) and subtracts `sum(base_weight * recency_weight)` across deduplicated active flags (`OPEN`, `ASSIGNED`, `CONFIRMED`), clamped to `[0.0, 100.0]`:
    - **Severity weights**: `HIGH = 30.0`, `MEDIUM = 15.0`, `LOW = 5.0`.
    - **Recency multiplier (`age_days = max(0, (as_of_date - flag.date).days)`)**: `0–7 days = 1.00`, `8–30 days = 0.75`, `> 30 days = 0.50` floor (older unresolved flags retain reduced weight rather than disappearing).
    - **Exclusions & safeguards**: `RESOLVED` and `FALSE_POSITIVE` flags contribute `0` penalty; refreshed flags are deduplicated per centre using `(centre_id, flag_type, COALESCE(camera_id, 00000000-0000-0000-0000-000000000000))` matching PostgreSQL `uq_flags_active_dedup` (so distinct centres remain independent and `NULL` `camera_id` values deduplicate safely); missing or `UNKNOWN` camera evidence never deducts points and is surfaced via `evidence_status` (`VERIFIED_EVIDENCE_PRESENT`, `UNVERIFIED_COVERAGE`, `NO_EVIDENCE`).
  - **Advisory Risk Tiers**: `score < 50.0 = HIGH_RISK`, `50.0 <= score < 80.0 = MODERATE_RISK`, `score >= 80.0` with `VERIFIED_EVIDENCE_PRESENT = LOW_RISK`, and `score >= 80.0` with `UNVERIFIED_COVERAGE` or `NO_EVIDENCE` = **`INSUFFICIENT_EVIDENCE`** (unassessed centres are never labelled `LOW_RISK` or ranked above verified `LOW_RISK` under `sort_order=desc`). This score prioritizes human inspection and is **not** a verified fraud prediction.
- **Endpoints (`admin`, `inspector`, `viewer`, strictly read-only)**:
  - `GET /api/v1/centres/compliance` (query: `state`, `is_active=true`, `sort_order=asc|desc`, `as_of_date`, `limit`, `offset`): Returns ranked `CentreComplianceListResponse`.
  - `GET /api/v1/centres/{id}/compliance` (query: `as_of_date`): Returns `CentreComplianceScoreResponse` (`404 CENTRE_NOT_FOUND` if missing).

```json
{
  "centre_id": "8f3b610c-3331-4899-b1d3-356ee19159d2",
  "centre_code": "HR-GGN-0104",
  "centre_name": "Pradhan Mantri Kaushal Kendra (PMKK) - Gurugram",
  "state": "Haryana",
  "district": "Gurugram",
  "is_active": true,
  "compliance_score": 70.0,
  "risk_level": "MODERATE_RISK",
  "evidence_status": "VERIFIED_EVIDENCE_PRESENT",
  "active_flag_count": 1,
  "excluded_closed_flag_count": 0,
  "total_penalty_applied": 30.0,
  "severity_breakdown": {"HIGH": 1, "MEDIUM": 0, "LOW": 0},
  "contributing_flags": [
    {
      "flag_id": "716e1693-f699-4670-8010-7b1a97f4d725",
      "flag_type": "GHOST_ATTENDANCE_MISMATCH",
      "severity": "HIGH",
      "status": "OPEN",
      "date": "2026-12-14",
      "age_days": 1,
      "recency_bucket": "RECENT_0_7D",
      "base_weight": 30.0,
      "recency_weight": 1.0,
      "penalty_points": 30.0
    }
  ],
  "explanation": "Score 70.0/100 (MODERATE_RISK): 1 active unresolved flag(s) [HIGH=1] deducted 30.00 point(s) from baseline 100.0 (excluded 0 closed flag(s)).",
  "disclaimer": "Advisory prioritization score derived from active unresolved flags for human review; not proof of fraud or wrongdoing.",
  "as_of_date": "2026-12-15",
  "scored_at": "2026-12-15T02:15:00Z"
}
```

### 6.7 Camera Health & Anti-Tampering Detection (Implemented in Module 2.9)
- **Telemetry Ingestion (`POST /api/v1/camera-health`)** (`X-Device-Key` auth):
  - Accepts versioned `schema_version: "1.0"` edge observations (`edge/camera_health.py`), queued safely through the existing SQLite `OfflineReadingQueue` (`edge/offline_queue.py`) alongside occupancy readings.
  - Enforces device-key `centre_id`/`camera_id` scoping (`403`), future-timestamp skew limits (`400 TIMESTAMP_FUTURE`), and idempotency on `(camera_id, timestamp)` via `uq_camera_health_camera_timestamp` (`201 Created` on insert, `200 OK` on replay).
  - Updates `cameras.last_telemetry_at` on every valid authenticated telemetry submission, while advancing `cameras.last_seen_at` (`last_frame_at`) **only** when `frame_captured=true` (`health_status != "FEED_UNAVAILABLE"`), keeping edge-device connectivity separate from camera-feed availability. Existing `POST /api/v1/readings` remains unchanged and updates both `last_telemetry_at` and `last_seen_at` on valid reading inserts.

```json
{
  "schema_version": "1.0",
  "centre_id": "a1000000-0000-4000-8000-000000000001",
  "camera_id": "fd38f22b-3065-4f94-a354-0255739d54d0",
  "timestamp": "2026-12-15T09:00:00Z",
  "frame_captured": true,
  "health_status": "DEGRADED",
  "frame_quality": 0.01,
  "brightness_score": 0.02,
  "mean_luminance": 3.5,
  "sharpness_score": 0.0,
  "laplacian_variance": 0.0,
  "dark_pixel_ratio": 0.99,
  "texture_std": 1.1,
  "black_frame_detected": true,
  "blurred_detected": false,
  "obstruction_suspected": true,
  "scene_change_score": 0.0,
  "scene_change_detected": false,
  "frame_fingerprint": "9f86d081884c7d659a2feaa0c55ad015",
  "perceptual_hash": "0000000000000000",
  "repeated_frame_count": 0,
  "loop_suspected": false,
  "reason_codes": ["CAMERA_BLACK_FRAME", "CAMERA_OBSTRUCTED"],
  "details": {"black_streak": 3, "obstruction_streak": 3}
}
```

- **Read-Only Status & History (`admin`, `inspector`, `viewer`)**:
  - `GET /api/v1/centres/{id}/camera-health` (optional `camera_id`, `limit`): Returns independent per-camera edge-device connectivity (`connectivity_state`: `ONLINE`, `DELAYED_IN_GRACE`, `OFFLINE`, `INACTIVE`, `NEVER_SEEN` via `last_telemetry_at`) alongside camera-feed state (`feed_state`: `HEALTHY`, `WARNING`, `DEGRADED`, `UNAVAILABLE`, `INACTIVE`, `UNKNOWN` via `last_frame_at`/`last_seen_at`), active camera-health flags, and recent observations.
  - `GET /api/v1/cameras/{camera_id}/health` (`limit`): Returns single-camera health summary and history.
- **Explicit & Scheduled Evaluation (`admin`, `inspector`, Celery)**:
  - `POST /api/v1/centres/{id}/camera-health/evaluate` (`as_of_timestamp`, `async_mode=false|true`): Evaluates sustained signals (`CAMERA_OFFLINE` on stale device telemetry, `CAMERA_FEED_UNAVAILABLE` on consecutive unavailable frames while device is communicating, `CAMERA_BLACK_FRAME`, `CAMERA_BLURRED`, `CAMERA_OBSTRUCTED`, `CAMERA_SCENE_CHANGED`, `CAMERA_LOOP_SUSPECTED`) as `MEDIUM` flags reusing `flags`, `flag_audit_logs`, `uq_flags_active_dedup`, and Module 2.3 inspector lifecycle APIs.
  - Celery task `workers.evaluate_camera_health` and periodic Beat task `workers.evaluate_all_camera_health` (`pop-periodic-camera-health`, every `CAMERA_HEALTH_EVALUATION_MINUTES=15` min).
- **Configurable Thresholds & Safeguards**:
  - Edge (`edge/config.yaml` `camera_health`): sustained hysteresis (`>= 3` frames), Laplacian blur + texture check, lighting-invariant ZNCC structural scene comparison, and cyclic multi-frame dHash loop detection (immune to genuinely static classrooms).
  - Backend (`Settings`): `CAMERA_OFFLINE_STALE_MINUTES=30`, `CAMERA_OFFLINE_GRACE_MINUTES=15` (`45m` offline cutoff), `CAMERA_HEALTH_WINDOW_SIZE=12`, `CAMERA_HEALTH_MIN_SUSTAINED_OBSERVATIONS=3`, `CAMERA_HEALTH_LOOKBACK_HOURS=24`.
  - Healthy observations never auto-resolve active flags; inactive (`is_active=false`) and never-seen cameras are never falsely flagged offline.
  - **Privacy & Scope**: Raw frames and biometrics are never uploaded or persisted. Live RTSP reconnect handling remains explicitly unverified/out-of-scope (tested against recorded video and synthetic frames).
