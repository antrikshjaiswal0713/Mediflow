# Mediflow

**Everything media. One flow.**

Mediflow is a public-facing, free media web platform (planned to be supported by future non-intrusive advertisements) built with **React + Vite** on the frontend and **FastAPI + FFmpeg/FFprobe** on the backend.

## Milestone 6.3 Capabilities

- **Secure Local MP4 Conversion (`POST /api/jobs` & `GET /api/jobs/{job_id}/download`)**
  - Converts authorized local video uploads (`MP4`, `WebM`, `MOV`, `MKV` up to `200 MB`) into browser-ready **MP4 (`H.264 / libx264` + `AAC` + `+faststart`)** using server-managed presets (`High`: CRF `18`, `Medium`: CRF `23`, `Low`: CRF `28`) while stripping non-media metadata/subtitles and preserving silent video safely via `-an`.
  - Runs FFprobe validation (`-protocol_whitelist file`) before conversion to verify container integrity, video streams, maximum duration (`600s` default), and maximum resolution (`1920x1080` default).
  - Enforces live output size limits (`250 MB` default), conversion timeout (`300s` default), bounded stderr capture, machine-readable progress (`-progress pipe:1`, `0–99%` until verified `100%`), post-conversion FFprobe verification, atomic promotion into `storage/outputs/`, and owner-scoped streaming downloads.
  - WebM/VP9 and audio conversion formats remain intentionally disabled in M6.3 and return HTTP `400`.
- **YouTube URL Recognition & Official Metadata Previews** (`POST /api/youtube/inspect`)
  - Validates allowlisted YouTube URL formats (`youtube.com/watch?v=`, `youtu.be/`, `/shorts/`, `/embed/`, `/live/`) and 11-character video IDs (`^[A-Za-z0-9_-]{11}$`).
  - Queries only YouTube's official oEmbed endpoint (`https://www.youtube.com/oembed`) using the validated video ID.
  - Displays title, channel/author, thumbnail, video ID, and a direct **Watch on YouTube** link.
- **Local Media Inspection via FFprobe** (`POST /api/media/probe`)
  - Accepts local video and audio uploads (`MP4`, `WebM`, `MOV`, `MKV`, `MP3`, `WAV`, `AAC`, `M4A`, `FLAC`, `OGG`) up to `200 MB`.
  - Streams uploads in bounded chunks to UUID-named temporary staging files, runs `ffprobe` safely via argument arrays, returns container/stream metadata, and deletes staged files immediately.
- **Dashboard UI, Job Persistence & Health Integration**
  - Responsive workspace with three clearly separated input modes: **YouTube URL**, **Local File**, and **Direct Media URL** (disabled placeholder for a future milestone).
  - Persistent local job engine backed by SQLite WAL (`storage/mediflow.db`), `HttpOnly` client ownership cookies (`mediflow_client_id`) with CSRF origin checks, bounded async worker lifecycle (`queued -> validating -> processing -> completed`), startup recovery (`WORKER_INTERRUPTED`), and unbounded frontend polling with transient-error backoff.
  - Live FastAPI readiness indicator (`GET /api/health`) surfacing FFmpeg/FFprobe and MP4 codec/muxer availability without exposing internal filesystem paths.

> **Important Scope Note:** Milestone 6.3 is a **local single-process development** architecture only — it is **not** ready for public multi-worker production deployment. See [docs/security.md](docs/security.md) and [docs/media-processing-architecture.md](docs/media-processing-architecture.md) for required container/broker/proxy isolation before public launch.

## Why Arbitrary YouTube Video Extraction Is Not Implemented

YouTube's Terms of Service and official public APIs do not authorize third-party web applications to scrape or extract downloadable video/audio streams for arbitrary videos. Mediflow enforces a compliant workflow:

1. **YouTube URLs** are strictly parsed and inspected via official public metadata interfaces (`YouTube oEmbed`) to identify the video and link back to YouTube.
2. **Media inspection and future processing** operate only on **user-owned local uploads** (and, in a later milestone, authorized direct media links under SSRF controls).

Mediflow does **not** implement YouTube stream downloading, scraping, DRM circumvention, or access-control bypasses.

## Repository Structure

```text
Mediflow/
├── backend/              # FastAPI backend, Pydantic settings, services, and pytest suite
│   ├── app/
│   │   ├── api/          # Route handlers (health, youtube, media)
│   │   ├── core/         # Centralized pydantic-settings configuration
│   │   ├── schemas/      # Request/response Pydantic models
│   │   └── services/     # YouTube oEmbed & FFprobe inspection services
│   ├── tests/            # Offline backend test suite
│   ├── .env.example      # Backend environment template
│   └── requirements.txt
├── frontend/             # React + Vite dashboard application
│   ├── src/
│   │   ├── components/   # Layout, UI status cards, and MediaWorkspace
│   │   └── services/     # API client (VITE_API_BASE_URL)
│   └── .env.example      # Frontend environment template
├── docs/                 # Architecture, API, and security documentation
└── storage/              # Runtime temporary staging directory (ephemeral in Milestone 5)
```

## Environment Variables

### Backend (`backend/.env`)

Copy `backend/.env.example` to `backend/.env` if customization is needed:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `APP_NAME` | `Mediflow API` | FastAPI application title |
| `APP_VERSION` | `0.2.0` | Reported API version |
| `ENVIRONMENT` | `development` | Runtime environment label |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | Allowed frontend CORS origins |
| `FFMPEG_PATH` | `ffmpeg` | FFmpeg binary name on `PATH` or full path |
| `FFPROBE_PATH` | `ffprobe` | FFprobe binary name on `PATH` or full path |
| `MAX_UPLOAD_SIZE_MB` | `200` | Maximum uploaded file size in MB |
| `MULTIPART_OVERHEAD_BYTES` | `1048576` | Additional ASGI multipart body framing allowance (1 MB) |
| `STORAGE_DIR` | `./storage` | Base runtime staging and SQLite directory |
| `STAGING_ORPHAN_MAX_AGE_SECONDS` | `3600` | Age threshold for startup cleanup of stale `mfprobe_*` dirs |
| `JOB_OUTPUT_TTL_MINUTES` | `60` | Default output expiration window stored on job records |
| `WORKER_CONCURRENCY` | `1` | Bounded in-process async job worker count |
| `WORKER_QUEUE_MAX_SIZE` | `20` | Maximum in-memory asyncio worker queue buffer |
| `WORKER_MAX_PENDING_JOBS` | `50` | Maximum durable pending backlog (`queued`+`validating`+`processing`+reservations) |
| `WORKER_DISPATCH_INTERVAL_SECONDS` | `0.25` | Bounded dispatcher refill polling interval in seconds |
| `MAX_MEDIA_DURATION_SECONDS` | `600` | Maximum allowed input duration in seconds for conversion |
| `MAX_VIDEO_WIDTH` | `1920` | Maximum allowed video long-edge dimension in pixels |
| `MAX_VIDEO_HEIGHT` | `1080` | Maximum allowed video short-edge dimension in pixels |
| `MAX_OUTPUT_SIZE_MB` | `250` | Maximum allowed converted MP4 output size in MB (enforced live & post-run) |
| `CONVERSION_TIMEOUT_SECONDS` | `300` | Maximum FFmpeg conversion execution time in seconds |
| `FFMPEG_THREADS` | `2` | Thread limit passed to FFmpeg encoder (`0` = default) |
| `SUBPROCESS_STDERR_MAX_BYTES` | `16384` | Bounded stderr diagnostic capture per FFprobe/FFmpeg invocation |
| `RATE_LIMIT_JOBS_MAX` | `20` | Max `POST /api/jobs` requests per IP per window (dev) |
| `FFPROBE_TIMEOUT_SECONDS` | `15` | FFprobe subprocess timeout in seconds |
| `FFPROBE_MAX_CONCURRENT` | `2` | Maximum concurrent FFprobe subprocesses |
| `FFPROBE_QUEUE_TIMEOUT_SECONDS` | `2.0` | Queue wait timeout before returning HTTP `429` |
| `YOUTUBE_OEMBED_TIMEOUT_SECONDS` | `5` | Timeout for official oEmbed requests |
| `YOUTUBE_OEMBED_MAX_BYTES` | `65536` | Maximum oEmbed JSON response size in bytes |
| `YOUTUBE_MAX_CONCURRENT` | `5` | Maximum concurrent YouTube oEmbed inspections |
| `YOUTUBE_QUEUE_TIMEOUT_SECONDS` | `2.0` | Queue wait timeout before returning HTTP `429` |
| `RATE_LIMIT_ENABLED` | `true` | Enable per-process development rate limiter (not multi-worker global) |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Sliding-window duration for development rate limits |
| `RATE_LIMIT_MEDIA_PROBE_MAX` | `20` | Max probe requests per IP per window (dev) |
| `RATE_LIMIT_YOUTUBE_MAX` | `30` | Max YouTube inspect requests per IP per window (dev) |

### Frontend (`frontend/.env`)

Copy `frontend/.env.example` to `frontend/.env` if the backend runs on a non-default origin:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `VITE_API_BASE_URL` | `http://127.0.0.1:8000` | Base URL for FastAPI API requests |

## Running Locally

### Prerequisites
- Python 3.12+ with `backend/venv`
- Node.js 20+ and npm
- `ffmpeg` and `ffprobe` available on `PATH` (or configured via `FFMPEG_PATH` / `FFPROBE_PATH`)

### 1. Start the FastAPI Backend

```powershell
cd backend
.\venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000 --reload
```

### 2. Start the React + Vite Frontend

```powershell
cd frontend
npm run dev -- --host 127.0.0.1 --port 5173
```

Open `http://127.0.0.1:5173` in your browser.

## Verification Commands

```powershell
# Backend test suite (runs offline with mocked YouTube oEmbed and local FFmpeg media)
# Test dependencies live in backend/requirements-dev.txt
cd backend
.\venv\Scripts\pytest.exe -v

# Frontend unit checks, lint & production build
cd frontend
node --test tests/mediaWorkspace.test.js
npm run lint
npm run build
```

## Documentation

- [Architecture Guide](docs/architecture.md)
- [Media Processing Architecture (M6.1 / M6.2)](docs/media-processing-architecture.md)
- [Media Processing API Contract (M6.1 / M6.2)](docs/media-processing-api.md)
- [API Reference (M5)](docs/api.md)
- [Security Controls](docs/security.md)
