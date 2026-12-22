# Mediflow API Reference (Milestone 5)

Base URL (default): `http://127.0.0.1:8000`

---

## `GET /`

Basic root status banner.

**Response `200 OK`**
```json
{
  "message": "Welcome to Mediflow API",
  "status": "running"
}
```

---

## `GET /api/health`

Reports service status and tool readiness without exposing internal filesystem paths.

**Response `200 OK`**
```json
{
  "status": "healthy",
  "service": "Mediflow Backend",
  "version": "0.2.0",
  "environment": "development",
  "capabilities": {
    "youtube_oembed": true,
    "ffmpeg": true,
    "ffprobe": true,
    "max_upload_mb": 200
  }
}
```

- If `ffmpeg` or `ffprobe` is missing on the host, the service still starts cleanly and reports `false` for the missing capability.

---

## `POST /api/youtube/inspect`

Validates a YouTube video URL against a strict hostname allowlist (`youtube.com`, `www.youtube.com`, `m.youtube.com`, `youtu.be`), extracts and validates the 11-character video ID (`^[A-Za-z0-9_-]{11}$`), and queries official YouTube oEmbed metadata.

**Request Body (`application/json`)**
```json
{
  "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
}
```

**Supported URL Formats**
- `https://youtube.com/watch?v=<video_id>`
- `https://www.youtube.com/watch?v=<video_id>`
- `https://youtu.be/<video_id>`
- `https://www.youtube.com/shorts/<video_id>`
- `https://www.youtube.com/embed/<video_id>`
- `https://www.youtube.com/live/<video_id>`

**Response `200 OK` (Metadata Available)**
```json
{
  "video_id": "dQw4w9WgXcQ",
  "title": "Sample Video Title",
  "author_name": "Channel Name",
  "author_url": "https://www.youtube.com/@channel",
  "thumbnail_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
  "original_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
  "watch_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
  "embed_url": "https://www.youtube.com/embed/dQw4w9WgXcQ",
  "metadata_status": "available",
  "status_message": "Official metadata retrieved via YouTube oEmbed. Metadata inspection does not provide a downloadable video file."
}
```

**Response `200 OK` (Private / Deleted / Restricted / Timeout)**
- Returns `metadata_status` as `"unavailable"`, `"restricted"`, `"timeout"`, or `"error"`, with `title`, `author_name`, `author_url`, and `thumbnail_url` set to `null`.

**Error Responses**
- `400 Bad Request`: Missing URL, invalid `Content-Length`, non-YouTube host, credentials, fragments, percent-encoded video ID, or malformed structure.
- `429 Too Many Requests`: Per-process development rate limit or YouTube inspection concurrency queue exceeded (includes `Retry-After`).

---

## `POST /api/media/probe`

Inspects a locally uploaded video or audio file via `ffprobe` using a temporary staging file that is deleted immediately upon completion or failure.

**Request (`multipart/form-data`)**
- Field `file`: Supported extensions:
  - Video: `.mp4`, `.webm`, `.mov`, `.mkv`
  - Audio: `.mp3`, `.wav`, `.aac`, `.m4a`, `.flac`, `.ogg`
- Maximum uploaded file size: `200 MB` (`MAX_UPLOAD_SIZE_MB`).
- Maximum total HTTP multipart body size (enforced at ASGI layer before multipart parsing): `200 MB + 1 MB` (`MAX_UPLOAD_SIZE_MB * 1024 * 1024 + MULTIPART_OVERHEAD_BYTES`).

**Response `200 OK`**
```json
{
  "filename": "sample.mp4",
  "extension": ".mp4",
  "media_kind": "video",
  "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
  "format_long_name": "QuickTime / MOV",
  "duration_seconds": 1.0,
  "file_size_bytes": 18672,
  "video_codec": "h264",
  "audio_codec": "aac",
  "width": 320,
  "height": 240,
  "frame_rate": 30.0,
  "audio_sample_rate": 44100,
  "video_stream_count": 1,
  "audio_stream_count": 1,
  "total_stream_count": 2
}
```

**Error Responses**
- `400 Bad Request`: Unsupported extension, empty file, mismatched file signature prefix, corrupted/non-media file, or mismatched/disallowed container format.
- `413 Content Too Large`: Request body exceeds the ASGI multipart body limit or uploaded file exceeds `MAX_UPLOAD_SIZE_MB`.
- `429 Too Many Requests`: Development rate limit or bounded FFprobe concurrency queue timeout exceeded (includes `Retry-After`).
- `503 Service Unavailable`: `ffprobe` executable is unavailable on the server.
- `504 Gateway Timeout`: `ffprobe` inspection exceeded `FFPROBE_TIMEOUT_SECONDS`.
