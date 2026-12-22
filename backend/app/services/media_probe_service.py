import asyncio
import json
import math
from pathlib import Path, PurePosixPath
import shutil
import time
import uuid

from fastapi import UploadFile

from app.core.config import Settings, resolve_executable
from app.schemas.media import MediaProbeResponse

VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mov", ".mkv"})
AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".aac", ".m4a", ".flac", ".ogg"})
ALLOWED_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

EXPECTED_FORMAT_TOKENS: dict[str, frozenset[str]] = {
    ".mp4": frozenset({"mp4", "mov", "m4a", "3gp"}),
    ".mov": frozenset({"mov", "mp4", "m4a"}),
    ".m4a": frozenset({"m4a", "mp4", "mov"}),
    ".webm": frozenset({"webm", "matroska"}),
    ".mkv": frozenset({"matroska", "webm"}),
    ".mp3": frozenset({"mp3"}),
    ".wav": frozenset({"wav"}),
    ".aac": frozenset({"aac"}),
    ".flac": frozenset({"flac"}),
    ".ogg": frozenset({"ogg"}),
}

UNSAFE_FORMAT_TOKENS = frozenset(
    {"hls", "applehttp", "dash", "concat", "sdp", "rtp", "rtsp", "tty"}
)

STAGING_DIR_PREFIX = "mfprobe_"
SIGNATURE_PREFIX_BYTES = 64
MOV_ATOM_SIGNATURES = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot"})


class MediaProbeError(Exception):
    """Domain error raised during upload validation or FFprobe inspection."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def extract_safe_display_filename(raw_filename: str | None) -> tuple[str, str]:
    """Return a sanitized basename and lowercase file extension without touching paths."""
    candidate = (raw_filename or "").replace("\x00", "").strip()
    basename = PurePosixPath(candidate.replace("\\", "/")).name
    if not basename or basename in {".", ".."}:
        raise MediaProbeError("Uploaded file must include a valid filename and extension.", 400)

    ext = Path(basename).suffix.lower()
    if not ext or ext not in ALLOWED_EXTENSIONS:
        supported = ", ".join(sorted(ALLOWED_EXTENSIONS))
        raise MediaProbeError(
            f"Unsupported media file extension '{ext or 'none'}'. Supported extensions: {supported}.",
            400,
        )

    sanitized_name = "".join(ch for ch in basename if ch.isprintable())
    return sanitized_name or f"media{ext}", ext


def _has_valid_mp3_frame_sync(prefix: bytes) -> bool:
    if len(prefix) < 4:
        return False
    b0, b1, b2 = prefix[0], prefix[1], prefix[2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return False
    version_bits = (b1 >> 3) & 0x03
    layer_bits = (b1 >> 1) & 0x03
    bitrate_idx = (b2 >> 4) & 0x0F
    sample_rate_idx = (b2 >> 2) & 0x03
    return (
        version_bits != 0x01
        and layer_bits != 0x00
        and bitrate_idx != 0x0F
        and sample_rate_idx != 0x03
    )


def _has_valid_aac_adts_sync(prefix: bytes) -> bool:
    if len(prefix) < 7:
        return False
    b0, b1, b2, b3, b4, b5 = prefix[0], prefix[1], prefix[2], prefix[3], prefix[4], prefix[5]
    if b0 != 0xFF or (b1 & 0xF0) != 0xF0:
        return False
    layer_bits = (b1 >> 1) & 0x03
    if layer_bits != 0x00:
        return False
    sample_rate_idx = (b2 >> 2) & 0x0F
    if sample_rate_idx == 0x0F:
        return False
    frame_length = ((b3 & 0x03) << 11) | (b4 << 3) | ((b5 & 0xE0) >> 5)
    return frame_length >= 7


def validate_file_signature(extension: str, prefix: bytes) -> None:
    """Validate that the uploaded file prefix matches a plausible signature for its extension."""
    if not prefix:
        raise MediaProbeError("Uploaded file is empty.", 400)

    matched = False
    if extension in {".mp4", ".m4a"}:
        if len(prefix) >= 8 and prefix[4:8] == b"ftyp":
            box_size = int.from_bytes(prefix[:4], "big")
            matched = box_size == 1 or box_size >= 8
    elif extension == ".mov":
        if len(prefix) >= 8 and prefix[4:8] in MOV_ATOM_SIGNATURES:
            box_size = int.from_bytes(prefix[:4], "big")
            matched = box_size == 1 or box_size >= 8
    elif extension in {".webm", ".mkv"}:
        matched = prefix.startswith(b"\x1a\x45\xdf\xa3")
    elif extension == ".wav":
        matched = len(prefix) >= 12 and prefix[:4] in {b"RIFF", b"RF64"} and prefix[8:12] == b"WAVE"
    elif extension == ".flac":
        matched = prefix.startswith(b"fLaC")
    elif extension == ".ogg":
        matched = prefix.startswith(b"OggS")
    elif extension == ".mp3":
        matched = prefix.startswith(b"ID3") or _has_valid_mp3_frame_sync(prefix)
    elif extension == ".aac":
        matched = prefix.startswith(b"ADIF") or _has_valid_aac_adts_sync(prefix)

    if not matched:
        raise MediaProbeError(
            f"Uploaded file signature does not match expected '{extension}' media format.",
            400,
        )


def cleanup_stale_staging_dirs(settings: Settings, *, now: float | None = None) -> int:
    """
    Safely purge orphaned Mediflow staging directories older than the configured age threshold.

    Only non-symlink directories owned by Mediflow (`mfprobe_*`) directly inside the
    configured `temp_staging_dir` are eligible, protecting active instances and unrelated files.
    """
    staging_root = settings.temp_staging_dir.resolve()
    if not staging_root.is_dir():
        return 0

    current_time = time.time() if now is None else now
    cutoff = current_time - settings.staging_orphan_max_age_seconds
    removed = 0

    for entry in staging_root.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not entry.name.startswith(STAGING_DIR_PREFIX):
            continue

        resolved_entry = entry.resolve()
        if resolved_entry == staging_root or not resolved_entry.is_relative_to(staging_root):
            continue

        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue

        if mtime <= cutoff:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1

    return removed


def _parse_positive_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return round(parsed, 3)


def _parse_positive_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _parse_frame_rate(raw_rate: object) -> float | None:
    if not isinstance(raw_rate, str) or "/" not in raw_rate:
        return _parse_positive_float(raw_rate)
    num_str, den_str = raw_rate.split("/", 1)
    if not (num_str.isdigit() and den_str.isdigit()):
        return None
    num = int(num_str)
    den = int(den_str)
    if num <= 0 or den <= 0:
        return None
    return round(num / den, 3)


async def _terminate_and_reap(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except BaseException:
        pass


async def _run_ffprobe(ffprobe_bin: str, staged_file: Path, timeout_seconds: float) -> dict:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-protocol_whitelist",
        "file",
        str(staged_file),
    ]

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise MediaProbeError("Unable to execute FFprobe on the server.", 503) from exc

    try:
        stdout_bytes, _ = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        await _terminate_and_reap(process)
        raise MediaProbeError("Media inspection timed out.", 504) from exc
    except BaseException:
        await _terminate_and_reap(process)
        raise

    if process.returncode != 0:
        raise MediaProbeError(
            "Unable to inspect uploaded file. The file may be corrupted or not a valid media container.",
            400,
        )

    try:
        payload = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MediaProbeError("FFprobe returned unreadable metadata.", 400) from exc

    if not isinstance(payload, dict):
        raise MediaProbeError("FFprobe returned an unexpected metadata structure.", 400)
    return payload


def _build_probe_response(
    probe_data: dict,
    display_name: str,
    extension: str,
    measured_size_bytes: int,
) -> MediaProbeResponse:
    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise MediaProbeError("Uploaded file does not contain valid media metadata.", 400)

    raw_format_name = str(fmt.get("format_name") or "").strip().lower()
    format_tokens = {token.strip() for token in raw_format_name.split(",") if token.strip()}
    if not format_tokens or (format_tokens & UNSAFE_FORMAT_TOKENS):
        raise MediaProbeError("Detected container format is not permitted.", 400)

    expected_tokens = EXPECTED_FORMAT_TOKENS[extension]
    if not (format_tokens & expected_tokens):
        raise MediaProbeError(
            f"Uploaded file content ({raw_format_name}) does not match extension '{extension}'.",
            400,
        )

    video_streams = [
        stream
        for stream in streams
        if isinstance(stream, dict)
        and stream.get("codec_type") == "video"
        and (stream.get("disposition") or {}).get("attached_pic", 0) != 1
    ]
    audio_streams = [
        stream
        for stream in streams
        if isinstance(stream, dict) and stream.get("codec_type") == "audio"
    ]

    if not video_streams and not audio_streams:
        raise MediaProbeError("No valid video or audio streams were found in the uploaded file.", 400)

    primary_video = video_streams[0] if video_streams else None
    primary_audio = audio_streams[0] if audio_streams else None

    if extension in AUDIO_EXTENSIONS and primary_video is not None and primary_audio is None:
        raise MediaProbeError(
            f"Audio extension '{extension}' requires an audio stream.",
            400,
        )

    duration_seconds = _parse_positive_float(fmt.get("duration"))
    if duration_seconds is None and primary_video is not None:
        duration_seconds = _parse_positive_float(primary_video.get("duration"))
    if duration_seconds is None and primary_audio is not None:
        duration_seconds = _parse_positive_float(primary_audio.get("duration"))

    frame_rate = None
    if primary_video is not None:
        frame_rate = _parse_frame_rate(primary_video.get("avg_frame_rate"))
        if frame_rate is None:
            frame_rate = _parse_frame_rate(primary_video.get("r_frame_rate"))

    media_kind = "video" if (extension in VIDEO_EXTENSIONS and primary_video is not None) else "audio"

    return MediaProbeResponse(
        filename=display_name,
        extension=extension,
        media_kind=media_kind,
        format_name=raw_format_name,
        format_long_name=fmt.get("format_long_name") or None,
        duration_seconds=duration_seconds,
        file_size_bytes=measured_size_bytes,
        video_codec=(primary_video.get("codec_name") or None) if primary_video else None,
        audio_codec=(primary_audio.get("codec_name") or None) if primary_audio else None,
        width=_parse_positive_int(primary_video.get("width")) if primary_video else None,
        height=_parse_positive_int(primary_video.get("height")) if primary_video else None,
        frame_rate=frame_rate,
        audio_sample_rate=(
            _parse_positive_int(primary_audio.get("sample_rate")) if primary_audio else None
        ),
        video_stream_count=len(video_streams),
        audio_stream_count=len(audio_streams),
        total_stream_count=len(streams),
    )


async def probe_uploaded_media(
    upload: UploadFile,
    settings: Settings,
    ffprobe_semaphore: asyncio.Semaphore | None = None,
) -> MediaProbeResponse:
    """Stage an upload via UUID paths, verify signature & FFprobe under bounded concurrency, and clean up."""
    display_name, extension = extract_safe_display_filename(upload.filename)

    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if ffprobe_bin is None:
        raise MediaProbeError("FFprobe is not available on the server.", 503)

    staging_root = settings.temp_staging_dir.resolve()
    staging_root.mkdir(parents=True, exist_ok=True)

    staged_dir = staging_root / f"{STAGING_DIR_PREFIX}{uuid.uuid4().hex}"
    staged_file = staged_dir / f"{uuid.uuid4().hex}{extension}"

    if not staged_file.resolve().is_relative_to(staging_root):
        raise MediaProbeError("Invalid staging target.", 400)

    staged_dir.mkdir(parents=True, exist_ok=True)

    total_bytes = 0
    max_bytes = settings.max_upload_size_bytes
    chunk_size = settings.upload_chunk_size_bytes
    prefix_buf = bytearray()
    signature_validated = False

    try:
        with staged_file.open("wb") as handle:
            while True:
                chunk = await upload.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise MediaProbeError(
                        f"Uploaded file exceeds the maximum allowed size of {settings.max_upload_size_mb} MB.",
                        413,
                    )

                if not signature_validated:
                    needed = SIGNATURE_PREFIX_BYTES - len(prefix_buf)
                    if needed > 0:
                        prefix_buf.extend(chunk[:needed])
                    if len(prefix_buf) >= SIGNATURE_PREFIX_BYTES:
                        validate_file_signature(extension, bytes(prefix_buf))
                        signature_validated = True

                handle.write(chunk)

        if total_bytes == 0:
            raise MediaProbeError("Uploaded file is empty.", 400)

        if not signature_validated:
            validate_file_signature(extension, bytes(prefix_buf))

        semaphore = ffprobe_semaphore or asyncio.Semaphore(settings.ffprobe_max_concurrent)
        acquired = False
        try:
            await asyncio.wait_for(
                semaphore.acquire(),
                timeout=settings.ffprobe_queue_timeout_seconds,
            )
            acquired = True
        except TimeoutError as exc:
            raise MediaProbeError(
                "Server media inspection capacity is currently busy. Please retry shortly.",
                429,
            ) from exc

        try:
            probe_data = await _run_ffprobe(
                ffprobe_bin=ffprobe_bin,
                staged_file=staged_file,
                timeout_seconds=settings.ffprobe_timeout_seconds,
            )
        finally:
            if acquired:
                semaphore.release()

        return _build_probe_response(probe_data, display_name, extension, total_bytes)
    finally:
        # Remove staged artifacts synchronously first so an async close failure or
        # cancellation never strands temporary files on disk.
        shutil.rmtree(staged_dir, ignore_errors=True)
        try:
            await upload.close()
        except Exception:
            pass
