# Mediflow — Media Processing Architecture (Milestone 6.1 – 6.4.3)

**Implementation Status:**
- **Milestone 6.4.3 (Operational — Secure MP3 Conversion Engine):** Implemented CBR MP3 conversion and audio extraction using `libmp3lame` (`High` -> `320 kbps`, `Medium` -> `192 kbps` default, `Low` -> `128 kbps`) for local audio (`.mp3`, `.wav`, `.aac`, `.m4a`, `.flac`, `.ogg`) and video (`.mp4`, `.mov`, `.webm`, `.mkv`) uploads. Reuses `validate_audio_job_media_with_ffprobe()` (4K/8K video extraction exempt from pixel resolution limits, `default` audio stream selection, defensive `disposition` dict parsing, `resolve_safe_input_file()` containment), enforces deterministic sample-rate clamping (`8,000–48,000 Hz`, never upsampling) and mono/stereo channel preservation (`<= 2` ch), disables video/cover-art/subtitle/data streams (`-vn -sn -dn -map_metadata -1 -map_chapters -1 -id3v2_version 0`), applies predicted MP3 size pre-checks, strict `1x MAX_OUTPUT_SIZE_MB` live work-dir monitoring, unconditional `CONVERSION_TIMEOUT_SECONDS`, mandatory post-conversion FFprobe output verification (`<= 600s` duration required regardless of input duration reliability), M6.3.1 strict pre-completion cleanup, owner-scoped `audio/mpeg` downloads, and dynamic health capability reporting (`conversion_formats.audio: ["MP3"]` when ready).
- **Milestone 6.4.2 (Included Baseline):** Cached FFmpeg encoder/muxer probing (`config.py`), reusable audio input validation (`conversion_service.py`), centralized `OUTPUT_FORMAT_METADATA` (`job_service.py`), and format-aware omitted quality defaults without SQLite schema changes.
- **Milestone 6.3.1 / 6.3 (Operational — Secure MP4 Conversion Engine):** FFprobe pre-validation (`duration <= MAX_MEDIA_DURATION_SECONDS`, resolution `<= MAX_VIDEO_WIDTH x MAX_VIDEO_HEIGHT`, `-protocol_whitelist file`), real FFmpeg H.264/AAC MP4 conversion (`libx264` / `aac` / `+faststart` / `-an` silent video handling) in per-job working dirs (`storage/work/mfjob_{id}`), genuine machine progress (`-progress pipe:1`, `0–99%`), live output size enforcement (`MAX_OUTPUT_SIZE_MB`), post-conversion FFprobe verification, strict input/work cleanup before `completed` commit, atomic promotion into `storage/outputs/{id}/`, owner-scoped download streaming (`GET /api/jobs/{id}/download` with `404`/`409`/`410`), and `cancel_requested == False` terminal DB guards.
- **Milestone 6.2.1 (Included Baseline):** SQLite WAL (`storage/mediflow.db`), `HttpOnly` cookie ownership + CSRF origin checks, admission reservations, DB-backed FIFO dispatcher/refill, short worker/cancel transactions, `INTERNAL_PROCESSING_ERROR` recovery, cooperative shutdown, and startup recovery (`WORKER_INTERRUPTED`).
- **Milestone 6.4.4+ / Future (Planned):** WAV (`pcm_s16le`) conversion engine, Audio Studio UI integration, WebM/VP9 conversion, automated retention expiry sweeper, storage disk quotas, and containerized worker isolation. **WAV, AAC, and WebM conversions remain disabled in M6.4.3.**
**Environment Scope:** Local single-process development architecture only — **not production-ready**.
**Target Baseline:** Milestone 5.1 (`master`)
**Product Scope:** Local video/audio file conversion for authorized user-provided media, preserving metadata-only YouTube inspection and excluding unauthorized extraction, DRM bypass, and remote URL fetching.

---

## 1. Architecture Decisions

1. **Local SQLite + Single-Process Bounded Async Worker (MVP)**:
   - Persistent job metadata uses **SQLite** (via `SQLAlchemy` already in `backend/requirements.txt` + stdlib `sqlite3`, configured with `PRAGMA journal_mode=WAL` and `busy_timeout=5000`).
   - Background execution uses an in-process `asyncio.Queue` + bounded worker tasks inside FastAPI's `lifespan` (`WORKER_CONCURRENCY`, default `1`–`2`).
   - Zero paid services or external brokers (no PostgreSQL, Redis, or Celery) are required for Milestone 6.
2. **Dynamic FFmpeg Capability Discovery**:
   - At startup, Mediflow probes `ffmpeg -hide_banner -encoders` and `ffmpeg -hide_banner -muxers` (with `shell=False`, `stdin=DEVNULL`, and bounded timeout) rather than hardcoding codec support.
   - A conversion target is exposed in `capabilities.conversion_formats` **only** when **both** its required FFmpeg encoder(s)/muxer/`ffprobe` readiness are verified **and** the application conversion engine is implemented (in M6.4.3: `video: ["MP4"]`, `audio: ["MP3"]`, while installed probe tooling for disabled engines such as `wav` remains reported separately in `capabilities.audio_capabilities`).
3. **Anonymous Client Ownership Without Full Accounts (Pre-M8 IDOR Defense)**:
   - Until user accounts arrive in Milestone 8, `POST /api/jobs` issues or reads a cryptographically random `HttpOnly`, `SameSite=Lax` client session cookie (`mediflow_client_id`), storing only its SHA-256 digest (`owner_token_hash`) on each job row.
   - All job status, listing, cancellation, and download endpoints enforce `owner_token_hash` matching so third parties cannot enumerate or download another user's files by guessing a job UUID.
4. **Real Machine-Readable FFmpeg Progress**:
   - Progress comes exclusively from `ffmpeg -progress pipe:1 -nostats` combined with `ffprobe`-measured input duration. No simulated timers or fabricated percentages are permitted.
5. **Lock-Protected Staging Ownership**:
   - Addresses M5.1's `M3` multi-instance cleanup limitation by pairing each active working directory with an advisory lockfile and SQLite state check rather than relying solely on directory `st_mtime`.

---

## 2. Job Lifecycle & State Machine

### States
- `queued`: Upload validated and persisted on disk; job row committed and awaiting a worker slot.
- `validating`: Worker acquired job, holds advisory lock, and is running `ffprobe` and policy checks (duration, resolution, stream compatibility).
- `processing`: `ffprobe` validation passed; `ffmpeg` conversion subprocess is actively executing.
- `completed`: `ffmpeg` exited `0`, output size is within bounds, post-conversion `ffprobe` verified valid output streams, and temporary input/work files are deleted.
- `failed`: Unrecoverable validation, policy, FFmpeg execution, timeout, or storage error occurred; temporary files cleaned.
- `cancelled`: Caller requested cancellation while `queued`, `validating`, or `processing`; subprocess terminated/reaped and all files cleaned.
- `expired`: Completed job output reached `expires_at` and was deleted from `storage/outputs/` by the retention sweeper.

### State Transition Diagram

```text
                       ┌───────────────────────────┐
                       │          queued           │
                       └───────┬───────────┬───────┘
         Worker dequeues       │           │ POST /api/jobs/{id}/cancel
         (atomic UPDATE)       ▼           ▼
                       ┌───────────┐   ┌───────────┐
              ┌────────│validating │──▶│ cancelled │◀────────┐
              │        └─────┬─────┘   └───────────┘         │
    Validation│              │                               │
    failed /  │              │ FFprobe & policy OK           │ Cancel requested
    policy    │              ▼                               │ (process killed
    rejected  │        ┌───────────┐                         │  & reaped)
              │        │processing ├─────────────────────────┘
              │        └──┬─────┬──┘
              │           │     │
              │  FFmpeg   │     │ FFmpeg exit 0 + size check +
              │  error /  │     │ output FFprobe verified
              ▼  timeout  ▼     ▼
        ┌───────────┐         ┌───────────┐   TTL reached   ┌───────────┐
        │  failed   │         │ completed ├────────────────▶│  expired  │
        └───────────┘         └───────────┘   (sweeper)     └───────────┘
```

### Transition Rules & Guard Enforcement

| Transition | Responsible Component | Preconditions & Atomic Guard |
| :--- | :--- | :--- |
| `(new) -> queued` | `POST /api/jobs` route | Upload <= 200 MiB, extension + 64-byte signature valid, capability enabled, disk quota OK, `authorization_confirmed=true`. |
| `queued -> validating` | Job worker | Atomic `UPDATE media_jobs SET status='validating', started_at=NOW WHERE id=:id AND status='queued'`. |
| `queued -> cancelled` | `POST /api/jobs/{id}/cancel` | Owner token matches; atomic `UPDATE ... WHERE id=:id AND status='queued'`. |
| `validating -> processing` | Job worker | `ffprobe` succeeds, `cancel_requested=0`, allowed container, `duration <= MAX_MEDIA_DURATION_SECONDS`, resolution & stream compatibility valid. |
| `validating -> failed` | Job worker | Corrupt media, unsupported/missing stream, policy breach (duration/resolution), or `ffprobe` error/timeout. |
| `validating -> cancelled` | Cancel endpoint + Worker | Cancel flag set while validating; worker aborts `ffprobe`, cleans files, sets `cancelled`. |
| `processing -> completed` | Job worker | `ffmpeg` exits `0`, `0 < output_size <= MAX_OUTPUT_SIZE_BYTES`, output `ffprobe` passes, input/work cleaned, `progress_percent=100`. |
| `processing -> failed` | Job worker | `ffmpeg` non-zero exit, execution timeout, output size exceeded, or invalid output file. |
| `processing -> cancelled` | Cancel endpoint + Worker | Cancel flag set; worker kills/reaps `ffmpeg`, deletes partial output + staging, sets `cancelled`. |
| `completed -> expired` | Retention sweeper | `expires_at <= NOW`; output file removed before marking `status='expired'`. |

**Invalid Transition Prevention**:
- `completed`, `failed`, `cancelled`, and `expired` are terminal states (except `completed -> expired` via the retention sweeper).
- All state updates use a single helper requiring `WHERE id = :id AND status IN (:expected_states)` and checking `rowcount == 1`. API calls attempting invalid transitions (e.g., cancelling a `completed` job) return `409 Conflict`.

---

## 3. Supported Conversions & Codec Matrix

### Inputs
- **Video**: `MP4`, `MOV`, `WebM`, `MKV`
- **Audio**: `MP3`, `WAV`, `AAC`, `M4A`, `FLAC`, `OGG`

### Outputs & FFmpeg Profiles

| Media Kind | Output Format | Muxer | Video Encoder | Audio Encoder | Required Capability Check |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Video | `MP4` | `mp4` | `libx264` (`yuv420p`, `+faststart`) | `aac` (optional `-map 0:a:0?`) | Muxer `mp4` + Encoders `libx264`, `aac` |
| Video | `WebM` | `webm` | `libvpx-vp9` | `libopus` (optional `-map 0:a:0?`) | Muxer `webm` + Encoders `libvpx-vp9`, `libopus` |
| Audio | `MP3` | `mp3` | *(stripped via `-vn`)* | `libmp3lame` | Muxer `mp3` + Encoder `libmp3lame` |
| Audio | `WAV` | `wav` | *(stripped via `-vn`)* | `pcm_s16le` | Muxer `wav` + Encoder `pcm_s16le` |
| Audio | `AAC` | `adts` | *(stripped via `-vn`)* | `aac` | Muxer `adts` + Encoder `aac` |

### Compatibility Rules
1. **Video Input -> Video Output (`MP4`, `WebM`)**: Requires `video_stream_count >= 1` (excluding `attached_pic`). Audio stream mapping uses `-map 0:v:0 -map 0:a:0?` so silent video files succeed without failing on a missing audio track.
2. **Video Input -> Audio Output (`MP3`, `WAV`, `AAC`)**: Supported audio extraction when `audio_stream_count >= 1`. Video tracks are stripped (`-vn -sn -dn`). Silent video -> audio returns `failed` (`NO_AUDIO_STREAM`).
3. **Audio Input -> Audio Output (`MP3`, `WAV`, `AAC`)**: Supported when `audio_stream_count >= 1`.
4. **Audio Input -> Video Output**: Rejected (`VIDEO_STREAM_REQUIRED`); Milestone 6 does not synthesize video streams for audio-only files.
5. **Subtitle & Data Tracks**: Stripped (`-sn -dn`) and metadata scrubbed (`-map_metadata -1`) by default for predictable container output and privacy.
6. **Quality Presets (`High`, `Medium`, `Low`)**: Mapped strictly server-side to preset CRF/bitrate/sample-rate tables; users cannot pass raw FFmpeg flags.

---

## 4. Job Execution & Progress Reporting

### Execution Lifecycle
1. **Creation (`POST /api/jobs`)**: Upload passes M5.1 `UploadBodyLimitMiddleware` (201 MiB total HTTP body limit), streams into `storage/inputs/{job_id}/input{ext}` with 200 MiB file cap and 64-byte signature validation, inserts `queued` SQLite row, and pushes `job_id` onto the bounded worker queue.
2. **Validation (`validating`)**: Worker acquires the FFprobe/conversion slot, acquires an advisory lock on `storage/work/mfjob_{job_id}/.lock`, runs `ffprobe` (`-protocol_whitelist file`), validates container/streams/duration/resolution, and persists `duration_seconds` and `input_format`.
3. **FFmpeg Execution (`processing`)**:
   - Invokes `ffmpeg` via `asyncio.create_subprocess_exec` (`shell=False`, `stdin=DEVNULL`).
   - Places `-protocol_whitelist file` immediately before `-i <input_path>` so inputs cannot invoke network/playlist protocols, and writes to `storage/work/mfjob_{job_id}/output_tmp.{ext}` with `-progress pipe:1 -nostats`.
   - Monitors output file size periodically (`output_size_bytes <= MAX_OUTPUT_SIZE_BYTES`) and enforces `MAX_FFMPEG_TIMEOUT_SECONDS`.
4. **Real Progress Parsing**:
   - Parses `out_time_us=<microseconds>` and `progress=continue|end` blocks emitted on stdout `pipe:1`.
   - Calculates `progress_percent = min(99, max(0, int((out_time_us / 1_000_000) / duration_seconds * 100)))` when `duration_seconds > 0`; leaves `progress_percent = null` if source duration is unknown.
   - Throttles SQLite writes (every >= 2% delta or >= 1s) to prevent lock contention.
5. **Output Verification (`completed`)**:
   - Runs `ffprobe` on `output_tmp.{ext}` to verify valid container and expected non-empty streams, moves/renames atomically to `storage/outputs/{job_id}/output.{out_ext}`, deletes `storage/inputs/{job_id}` and `storage/work/mfjob_{job_id}`, sets `progress_percent=100`, `status='completed'`, and `expires_at`.
6. **Cancellation**:
   - `POST /api/jobs/{id}/cancel` sets `cancel_requested=1` (and immediately transitions `queued -> cancelled`).
   - Worker polls/waits on cancellation event: immediately kills and reaps the `ffmpeg`/`ffprobe` process group, cleans all input/work/partial output files, and records `status='cancelled'`.

---

## 5. Security Controls & Worker Isolation

| Risk Area | Milestone 6 Control |
| :--- | :--- |
| Upload & Output Bombing | `200 MiB` upload file limit (`201 MiB` ASGI body limit); `MAX_OUTPUT_SIZE_MB` (e.g., `250 MiB`) checked during and after conversion. |
| Compute / Pixel Bombs | `MAX_MEDIA_DURATION_SECONDS` (e.g., `600s`), resolution cap (`max(w,h) <= 1920` and `min(w,h) <= 1080`), `-threads` limit, `MAX_FFMPEG_TIMEOUT_SECONDS` (e.g., `300s`). |
| Concurrency Exhaustion | Bounded worker pool (`WORKER_CONCURRENCY`, default `1`–`2`) + `MAX_QUEUED_JOBS` ceiling (`429`/`503` when queue full). |
| Command & Argument Injection | `shell=False` argument lists; preset-only mappings; zero user strings interpolated into FFmpeg args. |
| Path Traversal & Unsafe Downloads | UUID disk paths checked with `is_relative_to()`; download header uses sanitized ASCII filename (`Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`). |
| Protocol / Playlist Abuse | `-protocol_whitelist file` prior to `-i`, demuxer allowlist, `64`-byte prefix validation, pre- and post-conversion `ffprobe`. |
| Authorization / IDOR | SHA-256 hashed `HttpOnly` client session cookie checked on every job read, cancel, list, and download request. |

### Why Worker Isolation Is Mandatory Before Public Deployment
FFmpeg integrates complex native C demuxers and decoders (`libx264`, `libvpx`, `libopus`, `libmp3lame`, `mov`, `matroska`). Running `ffmpeg` inside the same host privilege boundary as the API server exposes environment variables, SQLite files, and network sockets if a parser vulnerability is ever triggered by crafted media. Before public deployment, FFmpeg conversion must move into a **separate non-root worker container** with a read-only rootfs (writable only on the job's scoped work volume), dropped Linux capabilities (`cap_drop: ALL`), `--network=none` (zero outbound network access), cgroup RAM/CPU limits, and no access to API/database secrets.

---

## 6. Database Schema Proposal (SQLite `media_jobs`)

Binary file contents are **never** stored in SQLite. Paths stored internally (`input_path`, `output_path`) are relative keys resolved strictly under `STORAGE_DIR` and are **never** returned in API responses.

```sql
CREATE TABLE media_jobs (
    id TEXT PRIMARY KEY,                          -- UUIDv4 string
    owner_token_hash TEXT NOT NULL,               -- SHA-256 of HttpOnly client session token
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'validating', 'processing',
        'completed', 'failed', 'cancelled', 'expired'
    )),
    media_kind TEXT NOT NULL CHECK (media_kind IN ('video', 'audio')),
    quality_preset TEXT NOT NULL CHECK (quality_preset IN ('High', 'Medium', 'Low')),
    authorization_confirmed INTEGER NOT NULL CHECK (authorization_confirmed IN (0, 1)),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),

    input_filename TEXT NOT NULL,                 -- Sanitized original display filename
    input_path TEXT,                              -- Relative path under storage/inputs/; NULL after cleanup
    output_filename TEXT,                         -- Sanitized download display filename
    output_path TEXT,                             -- Relative path under storage/outputs/; NULL until complete or after expiry

    input_size_bytes INTEGER NOT NULL CHECK (input_size_bytes > 0),
    output_size_bytes INTEGER,
    input_format TEXT,                            -- Detected FFprobe format_name
    output_format TEXT NOT NULL,                  -- MP4 | WebM | MP3 | WAV | AAC
    duration_seconds REAL,
    progress_percent INTEGER CHECK (progress_percent IS NULL OR (progress_percent >= 0 AND progress_percent <= 100)),
    error_code TEXT,
    error_message TEXT,                           -- Safe user-facing summary (no host paths)

    created_at TEXT NOT NULL,                     -- UTC ISO-8601 timestamp
    started_at TEXT,
    completed_at TEXT,
    expires_at TEXT NOT NULL,                     -- Output expiration UTC timestamp
    updated_at TEXT NOT NULL
);

CREATE INDEX ix_media_jobs_owner_created ON media_jobs (owner_token_hash, created_at DESC);
CREATE INDEX ix_media_jobs_status_created ON media_jobs (status, created_at ASC);
CREATE INDEX ix_media_jobs_status_expires ON media_jobs (status, expires_at);
```

---

## 7. Storage, Retention & Multi-Instance Cleanup

```text
storage/
├── mediflow.db                  # SQLite WAL database
├── inputs/{job_id}/input.{ext}  # Ephemeral upload; deleted once conversion ends
├── work/mfjob_{job_id}/         # Active FFmpeg dir + .lock advisory lockfile + output_tmp
├── outputs/{job_id}/output.{ext}# Validated deliverable; deleted at expires_at
└── temp/                        # M5 probe staging (mfprobe_*)
```

- **Fixing M5.1's `M3` Limitation**:
  - Active job workspaces (`mfjob_{job_id}`) hold an OS advisory lockfile (`.lock`) for the entire time a worker processes the job, and status is tracked in SQLite.
  - The retention/orphan sweeper never deletes any directory whose `.lock` is held or whose SQLite job row is still in `queued`, `validating`, or `processing` (even if an encode exceeds 1 hour), avoiding the age-only race across multiple instances.
- **Retention & Cleanup Schedule**:
  - `inputs/` and `work/`: deleted immediately upon `completed`, `failed`, or `cancelled`.
  - `outputs/`: retained until `expires_at` (default `60` minutes after `completed`), then deleted by the periodic sweeper (`status -> expired`) or sooner via `DELETE /api/jobs/{id}`.
  - Metadata retention: `expired`, `failed`, and `cancelled` rows older than `JOB_METADATA_RETENTION_HOURS` (e.g., `24h`–`168h`) are purged to keep SQLite compact.
  - **Disk Usage Guard**: `MAX_STORAGE_DISK_MB` (default `2048 MB`) + minimum free-space check runs before `POST /api/jobs` accepts new uploads, returning `507 Insufficient Storage` if capacity is reached.
- **Startup Crash Recovery**: On single-process startup, jobs left in `validating`/`processing` from an abrupt crash are marked `failed` (`error_code="WORKER_RESTARTED"`), and unlocked orphaned `mfjob_*` / `inputs/*` folders are cleaned.

---

## 8. Frontend Integration Plan

- **Preserved Dashboard & Brand**: Retains Midnight Navy (`#101827`), Navy Surface (`#17263B`), Electric Blue (`#2563EB`), Teal (`#20C997`), Soft Grey (`#F1F5F9`), White (`#FFFFFF`), `Manrope`/`Inter` typography, and responsive sidebar layout.
- **`MediaWorkspace.jsx` Evolution**:
  - Keeps **YouTube URL** (strictly metadata-only with Watch link) and **Direct Media URL** (disabled placeholder) cleanly separated from **Local File**.
  - Inside **Local File**:
    - File dropzone/picker with client validation + optional FFprobe inspection preview.
    - Video output formats (`MP4`, `WebM`) and Audio output formats (`MP3`, `WAV`, `AAC`) enabled dynamically from backend `/api/health` capabilities, plus Quality preset (`High`, `Medium`, `Low`) and explicit authorized-media attestation checkbox.
    - `"Convert Media"` button (`POST /api/jobs`) transitions to a live job card polling `GET /api/jobs/{id}` every `1s` (via `AbortController`, stopping on terminal state):
      - `queued` / `validating`: status badge + indeterminate spinner + `"Cancel Job"` button.
      - `processing`: real `progress_percent` progress bar (or indeterminate bar if duration unknown) + `"Cancel Job"` button.
      - `completed`: output size/format summary, expiry timestamp, `"Download Output"` button (`GET /api/jobs/{id}/download`), and `"Start New Conversion"` reset.
      - `failed` / `cancelled`: actionable error message mapped from `error_code` + `"Try Again"` action.
- **`Overview` Cards & `Job History` View**:
  - Hydrate `Total jobs`, `Completed jobs`, `Processing jobs`, `Failed jobs` and `Job History` list from `GET /api/jobs` (scoped to client's `HttpOnly` cookie), replacing Milestone 4/5's `—` placeholders once Milestone 6.2 is implemented.

---

## 9. M6.3.1 – M6.4.3 Implementation Notes, Concurrency Hardening & Limitations

- **M6.4.3 Active Audio Conversion Scope (`MP3` Only; `WAV`/`AAC`/`WebM` Disabled)**:
  - **CBR Bitrate Profiles & Sample-Rate / Channel Policy**: MP3 encoding (`libmp3lame`) maps server-managed presets cleanly to `High = 320 kbps`, `Medium = 192 kbps` (omitted default), and `Low = 128 kbps`. Target sample rates select the highest LAME-supported rate (`8000`, `11025`, `12000`, `16000`, `22050`, `24000`, `32000`, `44100`, `48000 Hz`) not exceeding source `sample_rate` (never upsampling); channels preserve `1 ch` mono and downmix `>= 2 ch` to `2 ch` stereo. Non-audio, cover-art, subtitle, data, and metadata streams are stripped (`-vn -sn -dn -map 0:a:<index> -map_metadata -1 -map_chapters -1 -id3v2_version 0`).
  - **Audio Stream Selection & Input Safeguards**: `validate_audio_job_media_with_ffprobe()` operates strictly on paths resolved via `resolve_safe_input_file()`, checks `isinstance(..., dict)` on `disposition`, excludes `attached_pic`, picks the `default` audio stream else first usable audio stream (`0:a:<N>`), validates `8,000–384,000 Hz` and `1–16` channels, exempts 4K/8K video inputs from MP4 resolution limits, and marks missing/inconsistent input durations `duration_reliable=False` / `duration_seconds=None`.
  - **Missing-Duration & Size Safeguards**: Unreliable or missing input durations skip fabricated progress percentages (`0%` until completion) and rely unconditionally on wall-clock `CONVERSION_TIMEOUT_SECONDS` (full process-tree reap via `taskkill.exe` on Windows / `os.killpg` on POSIX), live **1x** `MAX_OUTPUT_SIZE_MB` directory cap (without MP4's 2x `+faststart` allowance), and mandatory post-conversion FFprobe output verification (requiring valid `mp3` container/codec, single audio stream, zero video/artwork/subtitle/data streams, `8,000–48,000 Hz`, `1–2` channels, and verified positive output duration `<= 600s` regardless of input reliability). Reliable input durations also check estimated CBR byte size before launching FFmpeg (`OUTPUT_TOO_LARGE`).
  - **Dynamic Downloads & Admission Safety**: `OUTPUT_FORMAT_METADATA` marks `"mp3"` implemented (`audio/mpeg`, `.mp3`) and keeps `"wav"` disabled (`conversion_implemented=False`). `POST /api/jobs` rejects WAV/AAC/WebM upfront (`400`) and rejects MP3 upfront (`503`) if host FFmpeg/FFprobe capabilities are unavailable; `download_job_output()` and `job_to_response()` refuse outputs for unimplemented formats.
- **M6.3 Active Scope (`MP4`)**: Local video files (`MP4`, `MOV`, `WebM`, `MKV`) convert to **MP4 (`libx264` + `aac`)** with `High` CRF 18, `Medium` CRF 23, `Low` CRF 28, `-an` on silent videos, and even-dimension truncation (`scale=trunc(iw/2)*2:trunc(ih/2)*2`).
- **FFprobe Pre-Validation & Post-Verification**: Both input validation and converted MP4 verification execute via `subprocess.Popen(..., shell=False, stdin=DEVNULL)` in isolated process groups/sessions with `-protocol_whitelist file`, bounded stream draining (`SUBPROCESS_STDERR_MAX_BYTES`), strict timeouts, and active kill+reap on cancellation or worker shutdown.
- **Genuine Progress & Output Size Control**: Progress reads `-progress pipe:1` (`out_time_us` / `out_time` against FFprobe duration), updates SQLite only in monotonic `[0, 99]` increments via conditional short transactions (`WHERE status='processing' AND cancel_requested=0`), sets `100%` only upon final completion, and checks work-directory output size continuously so oversized outputs are terminated immediately (`OUTPUT_TOO_LARGE`).
- **Atomic Finalization & Terminal Cancellation Safety**: Verified outputs promote via atomic `os.replace()` into `storage/outputs/{job_id}/{uuid}.mp4`, temporary `inputs/` and `work/` directories are cleaned immediately, and terminal DB transitions (`completed` / `failed`) require `cancel_requested == False` so concurrent cancellations never get overwritten by completion.
- **Two Separate Capacity Limits (`WORKER_QUEUE_MAX_SIZE` vs `WORKER_MAX_PENDING_JOBS`)**:
  - `WORKER_QUEUE_MAX_SIZE` (default `20`): Bounds the in-memory `asyncio.Queue` buffer feeding active worker loops.
  - `WORKER_MAX_PENDING_JOBS` (default `50`): Bounds the durable SQLite pending backlog (`queued` + `validating` + `processing` rows plus active in-flight upload reservations). `POST /api/jobs` rejects requests with HTTP 429 only when durable backlog capacity is exhausted.
- **Queue Dispatcher & Refill (`_dispatcher_loop`)**:
  - A bounded asynchronous dispatcher queries SQLite for oldest eligible `queued` jobs (`ORDER BY created_at ASC, rowid ASC`) excluding job IDs currently tracked in `_tracked_jobs`.
  - Workers trigger an immediate dispatcher wakeup when completing a job or encountering errors, and a bounded wait (`WORKER_DISPATCH_INTERVAL_SECONDS`, default `0.25s`) guarantees no persisted queued job stays stranded.
- **Admission Reservations (`POST /api/jobs`)**:
  - Process-local admission reservations are checked atomically under `_admission_lock` against SQLite pending count + active reservations and released synchronously in `finally` across errors, upload disconnects (`BaseException`), and DB rollbacks.
- **Short SQLite WAL Transactions & Cancellation Races**:
  - The worker isolates `queued -> validating`, `validating -> processing`, throttled progress updates, and final terminal updates into short independent transactions with no SQLite locks held during FFprobe/FFmpeg runs.
  - `cancel_owned_job_concurrent()` runs write-first conditional SQL updates in short separate transactions to eliminate `SQLITE_BUSY_SNAPSHOT` failures.
- **Worker Exception Handling & Cooperative Shutdown**:
  - Unexpected non-`SQLAlchemyError` worker exceptions (`OSError`, `RuntimeError`, etc.) transition non-terminal active jobs to `failed` (`INTERNAL_PROCESSING_ERROR`), clean temporary `work/` folders, and keep the worker pool running.
  - `JobWorker.stop()` kills/reaps active FFprobe/FFmpeg subprocesses via `_stop_event`, stops admissions/dispatcher, drains unstarted `queued` items cleanly in SQLite, pushes sentinels only for live workers, and waits for worker threads before `engine.dispose()`, leaving interrupted jobs recoverable as `WORKER_INTERRUPTED` on restart.
- **Frontend Polling & Downloads**:
  - `pollJobUntilTerminal` polls active jobs until terminal status or permanent HTTP error (`400/401/403/404/410/422`), applies bounded exponential backoff (`1s -> 10s`) on transient failures, rejects mismatched/older/stale non-terminal updates via `mergeActiveJobState`, and guards cancel updates with generation checks. `Job History` auto-refreshes while active jobs exist and streams downloads via owner-scoped `GET /api/jobs/{id}/download`.
- **Local Development Architecture Only**: This system runs FFmpeg inside a single local API host/process with SQLite and an in-memory rate limiter and is **not production-ready**. Container worker isolation (`--network=none`), external broker coordination, shared/proxy rate limiting, disk quotas, and automated retention cleanup remain required before public deployment.

## 10. Dependencies & Remaining Risks

- **Dependencies**: Zero new mandatory external services. `SQLAlchemy` (`2.1.10`) and `python-multipart` are already installed; `sqlite3` is in Python's stdlib; `ffmpeg`/`ffprobe` (`9.1`) are installed locally. (`alembic` can optionally be added in M6.2 for schema migrations, or SQLAlchemy table creation used for initial MVP.)
- **Remaining Risks to Track**:
  - Single-process in-memory queue does not survive across multi-worker Gunicorn/Uvicorn processes without sharing SQLite `queued` polling or moving to a dedicated worker container.
  - WebM (`libvpx-vp9`) software encoding is significantly slower than H.264 (`libx264`), making strict `MAX_MEDIA_DURATION_SECONDS` and `MAX_FFMPEG_TIMEOUT_SECONDS` essential.
  - Running FFmpeg in the API container/host during local MVP is acceptable for development only; container sandboxing (`--network=none`) remains mandatory prior to public launch.
