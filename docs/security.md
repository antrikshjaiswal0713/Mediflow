# Mediflow Security Controls (Milestone 5.1)

## 1. HTTP Request-Body Limiting vs. Uploaded File Limit (`H1`)

Mediflow enforces two distinct size boundaries on `POST /api/media/probe`:

1. **Total HTTP Multipart Request Body Limit (ASGI Layer)**:
   - Configured as `MAX_UPLOAD_SIZE_MB * 1024 * 1024 + MULTIPART_OVERHEAD_BYTES` (default `200 MiB + 1 MiB = 210,763,776 bytes`).
   - Enforced by `UploadBodyLimitMiddleware` (`backend/app/core/body_limit.py`) **before** Starlette's `MultiPartParser` buffers or spools the request body.
   - Rejects oversized `Content-Length` headers immediately without reading body chunks, and counts streamed `http.request` body bytes on chunked/missing-`Content-Length` requests without buffering the body in memory.
   - Positioned inside `CORSMiddleware` so cross-origin `413` JSON responses still include valid CORS headers.
2. **Extracted Uploaded File Limit (Application Layer)**:
   - Configured via `MAX_UPLOAD_SIZE_MB` (default `200 MiB = 209,715,200 bytes`), enforced while streaming chunks to the temporary staging file.

### Production Reverse-Proxy Requirements
In any production deployment behind Nginx, Caddy, or a cloud load balancer, configure an explicit proxy-level request body cap and timeout (for example, in Nginx: `client_max_body_size 205m;`, `client_body_timeout 60s;`, `proxy_read_timeout 60s;`) so oversized requests are dropped at the edge before reaching the ASGI server.

## 2. Concurrency Bounds & Development Rate Limiting (`H2`)

- **FFprobe Semaphore**: `FFPROBE_MAX_CONCURRENT` (default `2`) and `FFPROBE_QUEUE_TIMEOUT_SECONDS` (default `2.0s`) bound concurrent `ffprobe` subprocesses and return HTTP `429` (`Retry-After`) when capacity is saturated. Semaphores always release in `finally` on success, failure, or task cancellation.
- **YouTube oEmbed Semaphore**: `YOUTUBE_MAX_CONCURRENT` (default `5`) and `YOUTUBE_QUEUE_TIMEOUT_SECONDS` (default `2.0s`) bound concurrent outbound metadata lookups.
- **Development Rate Limiter**: `InMemoryRateLimiter` (`backend/app/core/limits.py`) implements a per-process sliding window (`RATE_LIMIT_ENABLED`, `RATE_LIMIT_WINDOW_SECONDS`, `RATE_LIMIT_MEDIA_PROBE_MAX`, `RATE_LIMIT_YOUTUBE_MAX`).
  - **Important Limitation**: In-memory rate limiting is strictly **per process**. It does not coordinate across multiple Gunicorn/Uvicorn workers or containers. Production deployments must use reverse-proxy rate limiting and/or a shared store (e.g., Redis).

## 3. YouTube URL Inspection & oEmbed URL Validation (`M2`, `M5`, `L1`)

- **Strict hostname allowlist**: Only `youtube.com`, `www.youtube.com`, `m.youtube.com`, and `youtu.be` are accepted.
- **No arbitrary host fetching**: The backend validates the 11-character video ID (`^[A-Za-z0-9_-]{11}$`), constructs a canonical watch URL, and fetches exclusively `https://www.youtube.com/oembed` with `follow_redirects=False`, timeout (`5s`), and streaming size cap (`64 KB`).
- **URL smuggling protections**: Rejects non-`http`/`https` schemes, empty or non-empty URL credentials (`@` in authority), unexpected ports, URL fragments (`#...`), double slashes, and percent-encoded `v=` video IDs.
- **Strict non-200 handling**: `3xx` redirects and any non-`200` status are handled explicitly without parsing non-200 bodies as JSON.
- **Output URL sanitization**:
  - `author_url` is validated for `https://` and YouTube hostnames (`youtube.com`, `www.youtube.com`, `m.youtube.com`).
  - `thumbnail_url` is validated for `https://` and official YouTube image hosts (`i.ytimg.com`, `i1.ytimg.com`–`i4.ytimg.com`, `s.ytimg.com`, `img.youtube.com`, `yt3.ggpht.com`).
  - Invalid/unsafe URLs (`javascript:`, `data:`, `file:`, HTTP, private IPs, unapproved hosts) are dropped (`null`), and the frontend runs an independent `https:` allowlist check before rendering `<a>` or `<img>`.

## 4. File Signatures, FFprobe Isolation & Staging Cleanup (`M1`, `M3`)

- **Bounded prefix signature validation**: Reads up to the first `64` bytes before invoking `ffprobe` (never trusting client MIME type):
  - `.mp4` / `.m4a`: ISO-BMFF `ftyp` box (`bytes[4:8] == b"ftyp"`).
  - `.mov`: ISO-BMFF/QuickTime atom signatures (`ftyp`, `moov`, `mdat`, `free`, `skip`, `wide`, `pnot`).
  - `.webm` / `.mkv`: EBML header (`1A 45 DF A3`).
  - `.wav`: `RIFF....WAVE` (or `RF64....WAVE`).
  - `.flac`: `fLaC`.
  - `.ogg`: `OggS`.
  - `.mp3`: `ID3` header or valid 4-byte MPEG audio frame sync.
  - `.aac`: `ADIF` header or valid 7-byte ADTS frame sync (`layer == 00`, valid sample rate & frame length).
  - **Formats indistinguishable by short prefix alone**:
    - `.mp4`, `.mov`, and `.m4a` share ISO-BMFF `ftyp` headers.
    - `.webm` and `.mkv` share EBML headers (`1A 45 DF A3`).
    - Raw `.mp3` and `.aac` ADTS streams both start with `0xFF` frame sync bits (differentiated by MPEG vs ADTS layer bits and verified further by FFprobe).
    - Full container/stream verification always runs afterward via `ffprobe`.
- **Async FFprobe subprocess & cancellation**:
  - Uses `asyncio.create_subprocess_exec` (`shell=False`, `stdin=DEVNULL`, `-protocol_whitelist file`, unsafe demuxer token blocklist) with `asyncio.wait_for`.
  - On timeout or `asyncio.CancelledError`, kills and reaps the child `ffprobe` process before propagating.
  - Note: Subprocess resource limits (cgroups/container isolation) are deferred to container deployment.
- **Reliable cleanup & startup orphan sweep**:
  - `shutil.rmtree(staged_dir)` executes synchronously first inside `finally` so `upload.close()` failures or cancellations never orphan staging folders.
  - At startup, `cleanup_stale_staging_dirs()` removes only non-symlink `mfprobe_*` directories inside `storage/temp/` older than `STAGING_ORPHAN_MAX_AGE_SECONDS` (`3600s` default), avoiding active sibling worker files or unrelated directories.

## 5. MP4 Conversion Worker & Download Security (Milestone 6.3)

- **Process & Protocol Isolation (`backend/app/services/conversion_service.py`)**:
  - Pre-conversion FFprobe, FFmpeg MP4 transcoding, and post-conversion FFprobe all run with `shell=False`, argument lists, `stdin=DEVNULL`, and `-protocol_whitelist file` (disabling network/concat/playlist protocols).
  - Subprocesses run in isolated process groups/sessions (`CREATE_NEW_PROCESS_GROUP` on Windows, `start_new_session=True` on POSIX) so timeouts, cancellations, and server shutdown terminate and reap child processes deterministically.
  - Per-job outputs write to `storage/work/mfjob_{job_id}/{uuid}.mp4`, enforce live `MAX_OUTPUT_SIZE_MB` limits during encoding, pass FFprobe MP4/H.264/AAC verification, atomically rename into `storage/outputs/{job_id}/{uuid}.mp4`, and clean `inputs/` + `work/` immediately.
- **State Machine & Cancellation Guards**:
  - Terminal updates (`completed` / `failed`) require `cancel_requested == False` in the conditional SQL `WHERE` clause so a simultaneous user cancel is never overwritten by conversion completion.
- **Owner-Verified Download Streaming (`GET /api/jobs/{job_id}/download`)**:
  - Enforces SHA-256 `HttpOnly` client ownership cookies (`404` on unowned/missing), requires `completed` status (`409` otherwise) and non-expired TTL (`410` otherwise), resolves `output_path` solely from SQLite under `storage/outputs/` with symlink rejection, and streams chunks cleanly with `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, and sanitized ASCII `Content-Disposition` filenames.
- **Local-Development Boundary**: FFmpeg still executes on the API host inside one local process; isolated worker containers (`--network=none`, dropped capabilities, cgroup limits), shared/proxy rate limiting, and retention cleanup remain mandatory prior to public deployment.

## 6. Secure MP3 Conversion & Audio Foundations (Milestone 6.4.2 – 6.4.3)

- **Capability vs Enablement Separation**: `/api/health` exposes probed FFmpeg audio tooling (`libmp3lame` + `mp3`, `pcm_s16le` + `wav`) under `capabilities.audio_capabilities` while publishing only implemented & ready engines (`["MP3"]` when ready; `WAV` omitted with `conversion_implemented: false`). Job admission rejects unimplemented formats (`WAV`/`AAC`/`WebM` -> `400`) and rejects MP3 when host tooling is missing (`503`) before reserving queue capacity or staging uploads.
- **Reusable Audio Input Validation (`validate_audio_job_media_with_ffprobe`)**: Operates strictly on server paths resolved via `resolve_safe_input_file()`, checks 64-byte magic signatures, enforces safe container/demuxer tokens, guards non-dict `disposition` values, excludes `attached_pic` streams, verifies audio stream codec, `8,000–384,000 Hz` sample rates, and `1–16` channel bounds, checks both container and stream durations against `MAX_MEDIA_DURATION_SECONDS`, and exempts 4K/8K audio extractions from pixel resolution caps.
- **MP3 Command & Duration / Output-Size Controls (`M6.4.3`)**: Runs `ffmpeg` via argument arrays (`shell=False`, `-protocol_whitelist file` prior to `-i`), maps only selected `0:a:<index>`, strips video/artwork/subtitles/data/metadata (`-vn -sn -dn -map_metadata -1 -map_chapters -1 -id3v2_version 0`), clamps sample rate to LAME-supported `8,000–48,000 Hz` without upsampling, preserves mono / caps stereo (`<= 2` ch), enforces predicted CBR size pre-checks, enforces a strict **1x** `MAX_OUTPUT_SIZE_MB` live size cap in per-job `work/` directories, applies unconditional wall-clock `CONVERSION_TIMEOUT_SECONDS` (process-tree reap via `taskkill.exe` on Windows / `killpg` on POSIX), and requires mandatory post-conversion FFprobe output verification (container `mp3`, codec `mp3`, single audio stream, zero non-audio/artwork streams, `<= 48,000 Hz`, `1–2` ch, and verified duration `<= 600s` even when input duration was missing or inconsistent) before atomic promotion and strict pre-completion cleanup.
- **Dynamic Download Metadata**: Download streaming resolves extensions and `media_type` headers (`video/mp4`, `audio/mpeg`) dynamically from implemented entries in `OUTPUT_FORMAT_METADATA` (refusing unimplemented formats with `400`), while maintaining `409 Conflict` for incomplete jobs, `410 Gone` for expired jobs, symlink/traversal rejection, `X-Content-Type-Options: nosniff`, and `Cache-Control: no-store`.
- **Public Deployment Still Blocked**: Host-level FFmpeg execution in one local process requires containerized worker isolation (`--network=none`, dropped capabilities, cgroup limits), shared/proxy rate limiting, and storage retention automation prior to public launch.
