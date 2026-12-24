# Mediflow — Media Processing API Contract (Milestone 6.1 – 6.4.3)

**Implementation Status:**
- **Implemented in M6.3 – M6.4.3:** `POST /api/jobs` enables **MP4** (video inputs `MP4`/`MOV`/`WebM`/`MKV`, default `High`) and **MP3** (audio inputs `MP3`/`WAV`/`AAC`/`M4A`/`FLAC`/`OGG` + video inputs `MP4`/`MOV`/`WebM`/`MKV` with audio, CBR `High=320k`/`Medium=192k` default/`Low=128k`; rejects missing tooling `503`), `GET /api/jobs/{job_id}`, `GET /api/jobs/{job_id}/download` (owner-verified streaming for implemented formats only via `video/mp4` / `audio/mpeg`, `400`/`404`/`409`/`410`), `POST /api/jobs/{job_id}/cancel`, `GET /api/jobs`, and `GET /api/health` (`conversion_formats`: `{"video": ["MP4"], "audio": ["MP3"]}` when ready).
- **Deferred to M6.4.4+:** `WAV` conversion (remains disabled with `400` on admission & download), `Audio Studio` frontend UI, `WebM` conversion, `AAC` conversion, and automatic retention expiry sweeping.
**Scope Note:** Local single-process development API only (not ready for public multi-worker production).
**Base URL:** `http://127.0.0.1:8000`

---

## Authentication, Ownership Cookie & CSRF Protection

All `/api/jobs*` endpoints use an `HttpOnly`, `SameSite=Lax` cookie (`mediflow_client_id`, generated via `secrets.token_urlsafe(32)`, with `Secure` enabled automatically over HTTPS or when `ENVIRONMENT=production` / `COOKIE_SECURE=true`) issued on `POST /api/jobs` if not already valid.
- The backend stores only `SHA-256(mediflow_client_id)` as `owner_token_hash` (never the raw cookie or request-supplied owner IDs).
- Reads, cancellations, and listings verify `owner_token_hash` ownership; requests lacking a matching cookie receive `404 Not Found` on `/api/jobs/{job_id}` and `/cancel` (and empty items on `GET /api/jobs`).
- State-changing endpoints (`POST /api/jobs`, `POST /api/jobs/{job_id}/cancel`) validate `Origin` / `Referer` against `CORS_ORIGINS` (plus same-origin requests) and reject cross-site or cookie-authenticated requests lacking trusted `Origin` headers with `403 Forbidden`.
- Internal filesystem paths (`input_path`, `output_path`) and `owner_token_hash` are **never** exposed in any response.

---

## 1. Capability Discovery (`GET /api/health` Extension)

Existing `GET /api/health` reports implemented `conversion_formats` separately from installed FFmpeg encoder/muxer probes (`audio_capabilities`):

```json
{
  "status": "healthy",
  "service": "Mediflow Backend",
  "version": "0.3.0",
  "environment": "development",
  "capabilities": {
    "youtube_oembed": true,
    "ffmpeg": true,
    "ffprobe": true,
    "max_upload_mb": 200,
    "max_output_mb": 250,
    "max_duration_seconds": 600.0,
    "max_resolution": "1920x1080",
    "conversion_formats": {
      "video": ["MP4"],
      "audio": ["MP3"]
    },
    "audio_capabilities": {
      "mp3": {
        "encoder": "libmp3lame",
        "muxer": "mp3",
        "encoder_available": true,
        "muxer_available": true,
        "ffprobe_available": true,
        "ready": true,
        "conversion_implemented": true
      },
      "wav": {
        "encoder": "pcm_s16le",
        "muxer": "wav",
        "encoder_available": true,
        "muxer_available": true,
        "ffprobe_available": true,
        "ready": true,
        "conversion_implemented": false
      }
    }
  }
}
```

- Notice that `conversion_formats.audio` lists `"MP3"` only when `libmp3lame`, the `mp3` muxer, and `ffprobe` are all ready, while `wav` stays excluded (`conversion_implemented: false`) even when `pcm_s16le` is installed on the host.

---

## 2. Create Conversion Job

`POST /api/jobs`

Creates a conversion job from a local media upload, validates limits and signature upfront, stages input, and queues background processing.

### Request (`multipart/form-data`)

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `file` | File | Yes | Local video (`MP4`, `MOV`, `WebM`, `MKV`) or audio (`MP3`, `WAV`, `AAC`, `M4A`, `FLAC`, `OGG`) up to `200 MiB`. |
| `output_format` | String | Yes | Currently `MP4` or `MP3` in M6.4.3 (`WAV`, `AAC`, `WebM` are rejected upfront with `400`). |
| `quality_preset` | String | No | One of `High`, `Medium`, `Low`. When omitted, format-aware defaults apply (`MP4 -> High`, `MP3 -> Medium`, `WAV -> High`). Explicitly supplied presets are preserved. |
| `authorization_confirmed` | Boolean | Yes | Must be `true` confirming the user owns or is authorized to process the file. |

### Response `202 Accepted`

```json
{
  "id": "8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09",
  "status": "queued",
  "media_kind": "video",
  "input_filename": "demo_clip.mp4",
  "output_filename": null,
  "input_size_bytes": 4194304,
  "output_size_bytes": null,
  "input_format": null,
  "output_format": "MP4",
  "quality_preset": "High",
  "duration_seconds": null,
  "progress_percent": 0,
  "error_code": null,
  "error_message": null,
  "download_url": null,
  "created_at": "2026-12-20T09:00:00Z",
  "started_at": null,
  "completed_at": null,
  "expires_at": "2026-12-20T10:00:00Z"
}
```

### Error Responses
- `400 Bad Request`: Missing authorization confirmation, unsupported extension, mismatched file signature, empty file, or invalid `output_format` / `quality_preset`.
- `413 Content Too Large`: Total HTTP body > `201 MiB` (ASGI middleware) or uploaded file > `200 MiB`.
- `429 Too Many Requests`: Rate limit or durable pending-job backlog limit (`WORKER_MAX_PENDING_JOBS`, including active in-flight upload reservations) reached (includes `Retry-After`).
- `503 Service Unavailable`: Worker unavailable / shutting down, or (`M6.3+`) `ffmpeg`/`ffprobe` or target codec/muxer unavailable.
- `507 Insufficient Storage`: Configured `MAX_STORAGE_DISK_MB` quota reached (planned M6.3+).

---

## 3. Read Job Status

`GET /api/jobs/{job_id}`

Used by the frontend to poll real FFmpeg conversion progress and completion status.

### Response `200 OK` (While `processing`)

```json
{
  "id": "8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09",
  "status": "processing",
  "media_kind": "video",
  "input_filename": "demo_clip.mp4",
  "output_filename": null,
  "input_size_bytes": 4194304,
  "output_size_bytes": null,
  "input_format": "mov,mp4,m4a,3gp,3g2,mj2",
  "output_format": "MP4",
  "quality_preset": "High",
  "duration_seconds": 60.0,
  "progress_percent": 47,
  "error_code": null,
  "error_message": null,
  "download_url": null,
  "created_at": "2026-12-20T09:00:00Z",
  "started_at": "2026-12-20T09:00:01Z",
  "completed_at": null,
  "expires_at": "2026-12-20T10:00:00Z"
}
```

### Response `200 OK` (When `completed`)

```json
{
  "id": "8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09",
  "status": "completed",
  "media_kind": "video",
  "input_filename": "demo_clip.mp4",
  "output_filename": "demo_clip_converted.mp4",
  "input_size_bytes": 4194304,
  "output_size_bytes": 3211008,
  "input_format": "mov,mp4,m4a,3gp,3g2,mj2",
  "output_format": "MP4",
  "quality_preset": "High",
  "duration_seconds": 60.0,
  "progress_percent": 100,
  "error_code": null,
  "error_message": null,
  "download_url": "/api/jobs/8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09/download",
  "created_at": "2026-12-20T09:00:00Z",
  "started_at": "2026-12-20T09:00:01Z",
  "completed_at": "2026-12-20T09:00:18Z",
  "expires_at": "2026-12-20T10:00:00Z"
}
```

### Error Responses
- `404 Not Found`: Unknown `job_id` or `owner_token_hash` mismatch.

---

## 4. Cancel Job

`POST /api/jobs/{job_id}/cancel`

Cancels a `queued`, `validating`, or `processing` job and triggers subprocess termination and temporary file cleanup.

### Response `200 OK`

```json
{
  "id": "8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09",
  "status": "cancelled",
  "media_kind": "video",
  "input_filename": "demo_clip.mp4",
  "output_filename": null,
  "input_size_bytes": 4194304,
  "output_size_bytes": null,
  "input_format": "mov,mp4,m4a,3gp,3g2,mj2",
  "output_format": "MP4",
  "quality_preset": "High",
  "duration_seconds": 60.0,
  "progress_percent": 47,
  "error_code": "CANCELLED_BY_USER",
  "error_message": "Job cancelled by user request.",
  "download_url": null,
  "created_at": "2026-12-20T09:00:00Z",
  "started_at": "2026-12-20T09:00:01Z",
  "completed_at": "2026-12-20T09:00:09Z",
  "expires_at": "2026-12-20T10:00:00Z"
}
```

### Error Responses
- `404 Not Found`: Unknown `job_id` or owner mismatch.
- `409 Conflict`: Job is already in a terminal state (`completed`, `failed`, `cancelled`, `expired`).

---

## 5. Download Converted Output

`GET /api/jobs/{job_id}/download`

Streams the converted output file to the authorized owner.

### Response `200 OK`
- Binary stream (`video/mp4`, `video/webm`, `audio/mpeg`, `audio/wav`, or `audio/aac`).
- Security Headers:
  - `Content-Disposition: attachment; filename="demo_clip_converted.mp4"`
  - `X-Content-Type-Options: nosniff`
  - `Cache-Control: no-store`

### Error Responses
- `404 Not Found`: Unknown `job_id` or owner mismatch.
- `409 Conflict`: Job is not yet `completed` (e.g., still `processing` or `failed`).
- `410 Gone`: Output has expired (`status == "expired"` or `now >= expires_at`).

---

## 6. List Recent Jobs

`GET /api/jobs?limit=20&status=`

Returns recent jobs and aggregate status counts scoped strictly to the caller's client session cookie to populate Dashboard Overview counters (`Total`, `Completed`, `Processing`, `Failed`) and `Job History`.

### Response `200 OK`

```json
{
  "summary": {
    "total": 3,
    "completed": 2,
    "processing": 1,
    "failed": 0
  },
  "items": [
    {
      "id": "8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09",
      "status": "completed",
      "media_kind": "video",
      "input_filename": "demo_clip.mp4",
      "output_filename": "demo_clip_converted.mp4",
      "input_size_bytes": 4194304,
      "output_size_bytes": 3211008,
      "input_format": "mov,mp4,m4a,3gp,3g2,mj2",
      "output_format": "MP4",
      "quality_preset": "High",
      "duration_seconds": 60.0,
      "progress_percent": 100,
      "error_code": null,
      "error_message": null,
      "download_url": "/api/jobs/8e3b9f16-2c4a-4b11-9d21-6c8f3a1b7d09/download",
      "created_at": "2026-12-20T09:00:00Z",
      "started_at": "2026-12-20T09:00:01Z",
      "completed_at": "2026-12-20T09:00:18Z",
      "expires_at": "2026-12-20T10:00:00Z"
    }
  ]
}
```

---

## Standard Failure `error_code` Values

| `error_code` | Meaning |
| :--- | :--- |
| `INVALID_MEDIA_CONTAINER` | Uploaded file failed FFprobe inspection or container matching. |
| `UNSUPPORTED_INPUT_FORMAT` | Uploaded extension is not a supported video or audio input format for the target conversion. |
| `NO_VIDEO_STREAM` | Video conversion requested on media lacking a non-attached video stream. |
| `UNSUPPORTED_VIDEO_STREAM` | Primary video stream codec is unreadable or unsupported. |
| `INVALID_VIDEO_DIMENSIONS` | Video frame width or height metadata is invalid. |
| `NO_AUDIO_STREAM` | Audio validation found no usable non-artwork audio stream (`attached_pic` excluded). |
| `UNSUPPORTED_AUDIO_STREAM` | Audio codec unknown, sample rate outside `8,000–384,000 Hz`, or channels outside `1–16`. |
| `DURATION_EXCEEDED` | Input duration exceeds `MAX_MEDIA_DURATION_SECONDS`. |
| `RESOLUTION_EXCEEDED` | Input dimensions exceed `MAX_VIDEO_WIDTH` x `MAX_VIDEO_HEIGHT`. |
| `FFPROBE_TIMEOUT` | Pre-conversion FFprobe inspection timed out. |
| `FFPROBE_UNAVAILABLE` | FFprobe executable unavailable on the server. |
| `FFMPEG_UNAVAILABLE` | FFmpeg or required `libx264` / `aac` / `mp4` support unavailable. |
| `CONVERSION_TIMEOUT` | FFmpeg execution exceeded `CONVERSION_TIMEOUT_SECONDS`. |
| `OUTPUT_TOO_LARGE` | Generated output exceeded `MAX_OUTPUT_SIZE_MB` (enforced live & post-run). |
| `OUTPUT_VALIDATION_FAILED` | Output file failed post-conversion FFprobe MP4/H.264/AAC verification. |
| `FFMPEG_EXECUTION_FAILED` | FFmpeg exited with a non-zero status. |
| `INVALID_JOB_METADATA` | Ownership or authorization metadata invalid at execution time. |
| `INPUT_FILE_UNAVAILABLE` | Staged input upload missing or unsafe on disk. |
| `INTERNAL_PROCESSING_ERROR` | Safe fallback code when an unexpected internal worker error occurs while preparing a job. |
| `CANCELLED_BY_USER` | Job cancelled via `/cancel`. |
| `WORKER_INTERRUPTED` | Server stopped while job was active in `validating` or `processing`. |
