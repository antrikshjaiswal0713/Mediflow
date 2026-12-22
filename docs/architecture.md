# Mediflow Architecture (Milestone 5)

## Overview

Mediflow follows a decoupled client-server architecture designed to transition smoothly into a public, ad-supported free media workspace:

- **Frontend (`frontend/`)**: React 19 + Vite single-page workspace communicating with the FastAPI backend via `import.meta.env.VITE_API_BASE_URL` (default `http://127.0.0.1:8000`).
- **Backend (`backend/`)**: FastAPI application structured into:
  - `app/core/config.py`: Centralized `pydantic-settings` configuration and executable readiness checks (`ffmpeg`, `ffprobe`).
  - `app/core/body_limit.py`: Pre-multipart ASGI request-body size limiter for `POST /api/media/probe`.
  - `app/core/limits.py`: Bounded `asyncio.Semaphore` concurrency guards and per-process development rate limiter.
  - `app/api/`: Route handlers for health (`health.py`), YouTube oEmbed metadata (`youtube.py`), and temporary local media inspection (`media.py`).
  - `app/schemas/`: Strictly typed Pydantic v2 request/response contracts.
  - `app/services/`: Isolated business logic for YouTube URL parsing/oEmbed calls (`youtube_service.py`) and chunked upload + FFprobe execution (`media_probe_service.py`).

## Input Workflows

### 1. YouTube URL Recognition & Official Metadata Flow

```text
User URL ─▶ Frontend validation ─▶ POST /api/youtube/inspect
                                       │
                                       ▼
                        Strict URL & host allowlist check
                        + 11-char video_id extraction
                                       │
                                       ▼
                        Construct canonical watch URL:
                        https://www.youtube.com/watch?v={video_id}
                                       │
                                       ▼
                        Bounded httpx GET ─▶ https://www.youtube.com/oembed
                                       │
                                       ▼
                        Structured metadata + Watch on YouTube link
                        (no extracted media stream URLs)
```

- **Why official oEmbed only in Milestone 5**: YouTube oEmbed provides public title, author, and thumbnail metadata with zero API credentials or database caching, while avoiding any unauthorized stream scraping.
- **Graceful failure handling**: Unavailable (`404`), restricted (`401`/`403`), timed-out, or oversized oEmbed responses return structured statuses (`unavailable`, `restricted`, `timeout`, `error`) without inventing missing metadata.

### 2. Local Media Inspection Flow

```text
User file ─▶ Client extension/size check ─▶ POST /api/media/probe (multipart/form-data)
                                                │
                                                ▼
                                   ASGI UploadBodyLimitMiddleware
                                   (Content-Length & streamed byte cap)
                                                │
                                                ▼
                                   Extension + 64-byte signature prefix check
                                   + UUID staging path (`mfprobe_*`)
                                                │
                                                ▼
                                   Bounded FFprobe semaphore + async subprocess
                                   (timeout, kill/reap on cancel, -protocol_whitelist file)
                                                │
                                                ▼
                                   Container/stream validation ─▶ Metadata JSON
                                                │
                                                ▼
                                   finally: delete `mfprobe_*` staging directory first
```

- No database records or persistent jobs are created in Milestone 5.
- All temporary files live inside per-request UUID subdirectories under `storage/temp/` and are deleted in a `finally` block on both success and failure.

### 3. Direct Media URL (Deferred)

The **Direct Media URL** input mode is intentionally disabled in the Milestone 5 UI and marked as coming in a later milestone. Supporting external direct URLs safely requires full SSRF IP-pinning, redirect re-validation, and async background job queuing planned for later milestones.

## Planned Evolution (Post-Milestone 5)

- **Milestone 6**: Database persistence (SQLAlchemy + Alembic), background FFmpeg conversion worker queue, and TTL output cleanup.
- **Milestone 7**: SSRF-hardened authorized direct media URL ingestion.
- **Milestone 8+**: Public landing routes, user accounts, rate limiting/Turnstile protection, and clearly separated ad containers.
