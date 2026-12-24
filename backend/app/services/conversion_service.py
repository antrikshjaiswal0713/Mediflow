from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid

from app.core.config import Settings, get_tooling_readiness, resolve_executable
from app.services.media_probe_service import (
    ALLOWED_EXTENSIONS,
    AUDIO_EXTENSIONS,
    EXPECTED_FORMAT_TOKENS,
    MediaProbeError,
    SIGNATURE_PREFIX_BYTES,
    UNSAFE_FORMAT_TOKENS,
    VIDEO_EXTENSIONS,
    _parse_positive_float,
    _parse_positive_int,
    validate_file_signature,
)

logger = logging.getLogger("mediflow.conversion")

FFPROBE_STDOUT_MAX_BYTES = 1024 * 1024
OUT_TIME_RE = re.compile(r"^(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)$")
MIN_AUDIO_SAMPLE_RATE_HZ = 8000
MAX_AUDIO_SAMPLE_RATE_HZ = 384000
MIN_AUDIO_CHANNELS = 1
MAX_AUDIO_CHANNELS = 16

MP3_SUPPORTED_SAMPLE_RATES: tuple[int, ...] = (
    8000,
    11025,
    12000,
    16000,
    22050,
    24000,
    32000,
    44100,
    48000,
)

MP3_QUALITY_PRESETS: dict[str, dict[str, object]] = {
    "High": {
        "bitrate_kbps": 320,
        "bitrate_arg": "320k",
    },
    "Medium": {
        "bitrate_kbps": 192,
        "bitrate_arg": "192k",
    },
    "Low": {
        "bitrate_kbps": 128,
        "bitrate_arg": "128k",
    },
}

MP4_QUALITY_PRESETS: dict[str, dict[str, str]] = {
    "High": {
        "crf": "18",
        "preset": "medium",
        "audio_bitrate": "192k",
    },
    "Medium": {
        "crf": "23",
        "preset": "medium",
        "audio_bitrate": "128k",
    },
    "Low": {
        "crf": "28",
        "preset": "fast",
        "audio_bitrate": "96k",
    },
}


class ConversionStepError(Exception):
    """Safe, machine-coded conversion/validation failure."""

    def __init__(self, error_code: str, error_message: str) -> None:
        super().__init__(error_message)
        self.error_code = error_code
        self.error_message = error_message


class ConversionCancelledError(Exception):
    """Raised when active FFprobe/FFmpeg work observes a user cancellation request."""


class ConversionInterruptedError(Exception):
    """Raised when worker shutdown interrupts active FFprobe/FFmpeg work cleanly."""


@dataclass(frozen=True)
class ValidatedMediaInfo:
    format_name: str
    duration_seconds: float | None
    width: int
    height: int
    has_audio: bool
    video_codec: str
    audio_codec: str | None


@dataclass(frozen=True)
class ValidatedAudioInfo:
    format_name: str
    media_kind: str
    audio_stream_index: int
    audio_codec: str
    sample_rate: int
    channels: int
    duration_seconds: float | None
    duration_reliable: bool
    duration_source: str
    bit_rate: int | None
    audio_stream_count: int
    has_video_stream: bool


@dataclass(frozen=True)
class CompletedConversionOutput:
    relative_output_path: str
    output_size_bytes: int
    verified_duration_seconds: float | None = None


def select_mp3_sample_rate(source_sample_rate: int) -> int:
    """Select the highest LAME-supported sample rate <= source_sample_rate (never upsample)."""
    if not isinstance(source_sample_rate, int) or isinstance(source_sample_rate, bool):
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            "Source audio sample rate could not be validated.",
        )
    if source_sample_rate < MP3_SUPPORTED_SAMPLE_RATES[0]:
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            (
                f"Audio sample rate ({source_sample_rate} Hz) is below minimum supported rate "
                f"({MP3_SUPPORTED_SAMPLE_RATES[0]} Hz)."
            ),
        )
    eligible = [rate for rate in MP3_SUPPORTED_SAMPLE_RATES if rate <= source_sample_rate]
    return eligible[-1]


def select_mp3_channels(source_channels: int) -> int:
    """Preserve mono (1 ch) and downmix >= 2 channels cleanly to stereo (2 ch)."""
    if not isinstance(source_channels, int) or isinstance(source_channels, bool):
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            "Source audio channel count could not be validated.",
        )
    if source_channels < MIN_AUDIO_CHANNELS:
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            f"Audio channel count must be at least {MIN_AUDIO_CHANNELS}.",
        )
    return 1 if source_channels == 1 else 2


def estimate_mp3_output_bytes(duration_seconds: float, bitrate_kbps: int) -> int:
    """Estimate CBR MP3 byte size from validated duration and selected kilobit rate."""
    if not math.isfinite(duration_seconds) or duration_seconds <= 0 or bitrate_kbps <= 0:
        return 0
    return int(math.ceil((bitrate_kbps * 1000.0 / 8.0) * duration_seconds))


def parse_ffmpeg_progress_line(line: str) -> tuple[str, str] | None:
    """Parse a single key=value line from FFmpeg `-progress pipe:1` output safely."""
    stripped = (line or "").strip()
    if not stripped or "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    key = key.strip()
    value = value.strip()
    if not key or not value:
        return None
    return key, value


def parse_out_time_microseconds(key: str, value: str) -> int | None:
    """Extract non-negative microseconds from FFmpeg `out_time_us` or `out_time` fields."""
    if value.upper() == "N/A":
        return None

    if key == "out_time_us":
        try:
            parsed = int(value)
        except ValueError:
            return None
        return parsed if 0 <= parsed <= 10**13 else None

    if key == "out_time":
        match = OUT_TIME_RE.fullmatch(value)
        if not match:
            return None
        hours = int(match.group(1))
        minutes = int(match.group(2))
        seconds = float(match.group(3))
        if not math.isfinite(seconds):
            return None
        total_us = int(round(((hours * 3600) + (minutes * 60) + seconds) * 1_000_000))
        return total_us if total_us >= 0 else None

    return None


def compute_progress_percent(out_time_us: int, duration_seconds: float | None) -> int | None:
    """Compute genuine progress bounded to [0, 99] against validated duration."""
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return None
    if out_time_us < 0:
        return None
    ratio = (out_time_us / 1_000_000.0) / duration_seconds
    if not math.isfinite(ratio):
        return None
    return max(0, min(99, int(ratio * 100.0)))


def build_ffprobe_command(ffprobe_bin: str, media_file: Path) -> list[str]:
    """Build restricted local-file-only FFprobe argument array (`shell=False`)."""
    return [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-protocol_whitelist",
        "file",
        str(media_file),
    ]


def build_ffmpeg_mp4_command(
    ffmpeg_bin: str,
    input_file: Path,
    temp_output_file: Path,
    *,
    quality_preset: str,
    has_audio: bool,
    ffmpeg_threads: int,
) -> list[str]:
    """Build strict H.264/AAC MP4 conversion argument array with local file protocol only."""
    preset_cfg = MP4_QUALITY_PRESETS.get(quality_preset)
    if preset_cfg is None:
        raise ConversionStepError("INVALID_QUALITY_PRESET", "Unsupported quality preset.")

    cmd: list[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        "-i",
        str(input_file),
        "-map",
        "0:v:0",
    ]
    if has_audio:
        cmd.extend(["-map", "0:a:0"])
    else:
        cmd.append("-an")

    cmd.extend(
        [
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-preset",
            preset_cfg["preset"],
            "-crf",
            preset_cfg["crf"],
            "-pix_fmt",
            "yuv420p",
        ]
    )
    if has_audio:
        cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                preset_cfg["audio_bitrate"],
                "-ac",
                "2",
            ]
        )

    if ffmpeg_threads > 0:
        cmd.extend(["-threads", str(ffmpeg_threads)])

    cmd.extend(
        [
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            "-progress",
            "pipe:1",
            "-nostats",
            str(temp_output_file),
        ]
    )
    return cmd


def build_ffmpeg_mp3_command(
    ffmpeg_bin: str,
    input_file: Path,
    temp_output_file: Path,
    *,
    audio_stream_index: int,
    quality_preset: str,
    target_sample_rate: int,
    target_channels: int,
    ffmpeg_threads: int,
) -> list[str]:
    """Build strict CBR libmp3lame MP3 extraction/conversion args (`shell=False`, local file only)."""
    preset_cfg = MP3_QUALITY_PRESETS.get(quality_preset)
    if preset_cfg is None:
        raise ConversionStepError("INVALID_QUALITY_PRESET", "Unsupported quality preset.")
    if audio_stream_index < 0:
        raise ConversionStepError("UNSUPPORTED_AUDIO_STREAM", "Invalid audio stream index.")
    if target_sample_rate not in MP3_SUPPORTED_SAMPLE_RATES:
        raise ConversionStepError("UNSUPPORTED_AUDIO_STREAM", "Unsupported target MP3 sample rate.")
    if target_channels not in {1, 2}:
        raise ConversionStepError("UNSUPPORTED_AUDIO_STREAM", "Unsupported target MP3 channel count.")

    cmd: list[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-nostdin",
        "-protocol_whitelist",
        "file",
        "-i",
        str(input_file),
        "-vn",
        "-sn",
        "-dn",
        "-map",
        f"0:a:{audio_stream_index}",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:a",
        "libmp3lame",
        "-b:a",
        str(preset_cfg["bitrate_arg"]),
        "-ar",
        str(target_sample_rate),
        "-ac",
        str(target_channels),
        "-id3v2_version",
        "0",
    ]
    if ffmpeg_threads > 0:
        cmd.extend(["-threads", str(ffmpeg_threads)])

    cmd.extend(
        [
            "-f",
            "mp3",
            "-progress",
            "pipe:1",
            "-nostats",
            str(temp_output_file),
        ]
    )
    return cmd


def _resolve_windows_taskkill() -> str | None:
    """Resolve the fixed System32 taskkill.exe binary path on Windows."""
    if os.name != "nt":
        return None
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / "taskkill.exe"
    if candidate.is_file() and not candidate.is_symlink():
        return str(candidate)
    return None


def _terminate_and_reap_sync(proc: subprocess.Popen[bytes]) -> None:
    """
    Forcefully terminate and reap a subprocess and its process group / tree.

    - POSIX: kills the isolated process group via `os.killpg(proc.pid, SIGKILL)`.
    - Windows: invokes fixed `System32\\taskkill.exe /PID <pid> /T /F` first while
      parent->child tree links exist, then ensures direct `proc.kill()` fallback and
      reaps the handle via `proc.wait()`.
    """
    if proc.poll() is not None:
        return

    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        pid = proc.pid
        taskkill_exe = _resolve_windows_taskkill()
        if taskkill_exe and isinstance(pid, int) and pid > 0:
            try:
                res = subprocess.run(
                    [taskkill_exe, "/PID", str(pid), "/T", "/F"],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=5.0,
                    check=False,
                )
                if res.returncode != 0 and proc.poll() is None:
                    logger.warning(
                        "windows_taskkill_nonzero",
                        extra={"pid": pid, "returncode": res.returncode},
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning(
                    "windows_taskkill_error",
                    extra={"pid": pid, "error_type": type(exc).__name__},
                )
        elif proc.poll() is None:
            logger.warning("windows_taskkill_unavailable", extra={"pid": pid})

        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except OSError:
            pass


def _drain_stream_bounded(stream, max_bytes: int, sink: bytearray) -> None:
    """Continuously drain a pipe so child process never blocks while capping RAM usage."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = max_bytes - len(sink)
            if remaining > 0:
                sink.extend(chunk[:remaining])
    except (OSError, ValueError):
        pass


def _measure_dir_stats_bytes(directory: Path) -> tuple[int, int]:
    """Return (max_single_file_bytes, total_bytes) inside a work directory."""
    max_file = 0
    total = 0
    try:
        for entry in directory.iterdir():
            if not entry.is_symlink() and entry.is_file():
                sz = entry.stat().st_size
                total += sz
                if sz > max_file:
                    max_file = sz
    except OSError:
        return max_file, total
    return max_file, total


def _ensure_safe_subdir(storage_dir: Path, subdir: Path, label: str) -> Path:
    storage_dir.mkdir(parents=True, exist_ok=True)
    if storage_dir.is_symlink():
        raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", f"Unsafe storage root for {label}.")
    subdir.mkdir(parents=True, exist_ok=True)
    if subdir.is_symlink():
        raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", f"Unsafe {label} staging directory.")
    return subdir.resolve()


def _popen_isolated(cmd: list[str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, object] = {
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]


def _run_monitored_ffprobe(
    ffprobe_bin: str,
    media_file: Path,
    *,
    timeout_seconds: float,
    stderr_max_bytes: int,
    stop_event: threading.Event | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    cmd = build_ffprobe_command(ffprobe_bin, media_file)
    try:
        proc = _popen_isolated(cmd)
    except OSError as exc:
        raise ConversionStepError(
            "FFPROBE_EXECUTION_FAILED",
            "Unable to execute FFprobe on the server.",
        ) from exc

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    t_out = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stdout, FFPROBE_STDOUT_MAX_BYTES, stdout_buf),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stderr, stderr_max_bytes, stderr_buf),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + timeout_seconds
    last_cancel_check = 0.0

    try:
        while proc.poll() is None:
            now_mono = time.monotonic()
            if stop_event is not None and stop_event.is_set():
                _terminate_and_reap_sync(proc)
                raise ConversionInterruptedError("Shutdown interrupted FFprobe.")

            if now_mono >= deadline:
                _terminate_and_reap_sync(proc)
                raise ConversionStepError(
                    "FFPROBE_TIMEOUT",
                    "Media validation timed out before inspection could finish.",
                )

            if should_cancel is not None and (now_mono - last_cancel_check) >= 0.25:
                last_cancel_check = now_mono
                if should_cancel():
                    _terminate_and_reap_sync(proc)
                    raise ConversionCancelledError()

            time.sleep(0.05)

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    finally:
        if proc.poll() is None:
            _terminate_and_reap_sync(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    if proc.returncode != 0:
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Uploaded media could not be inspected or is corrupted.",
        )

    try:
        payload = json.loads(bytes(stdout_buf).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "FFprobe returned unreadable media metadata.",
        ) from exc

    if not isinstance(payload, dict):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "FFprobe returned an unexpected metadata structure.",
        )
    return payload


def validate_job_media_with_ffprobe(
    staged_file: Path,
    *,
    input_extension: str,
    settings: Settings,
    stop_event: threading.Event | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ValidatedMediaInfo:
    """Validate staged input container, video stream, resolution, and duration via FFprobe."""
    ext = input_extension.lower()
    if ext not in VIDEO_EXTENSIONS:
        raise ConversionStepError(
            "UNSUPPORTED_INPUT_FORMAT",
            "Only local video uploads (MP4, WebM, MOV, MKV) are supported for MP4 conversion.",
        )

    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if ffprobe_bin is None:
        raise ConversionStepError(
            "FFPROBE_UNAVAILABLE",
            "FFprobe is unavailable on the server.",
        )

    probe_data = _run_monitored_ffprobe(
        ffprobe_bin,
        staged_file,
        timeout_seconds=settings.ffprobe_timeout_seconds,
        stderr_max_bytes=settings.subprocess_stderr_max_bytes,
        stop_event=stop_event,
        should_cancel=should_cancel,
    )

    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Media container metadata is invalid or incomplete.",
        )

    raw_format_name = str(fmt.get("format_name") or "").strip().lower()
    format_tokens = {token.strip() for token in raw_format_name.split(",") if token.strip()}
    if not format_tokens or (format_tokens & UNSAFE_FORMAT_TOKENS):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Detected media container format is not permitted.",
        )

    expected_tokens = EXPECTED_FORMAT_TOKENS.get(ext, frozenset())
    if not (format_tokens & expected_tokens):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Uploaded file container does not match its declared video format.",
        )

    video_streams = [
        s
        for s in streams
        if isinstance(s, dict)
        and s.get("codec_type") == "video"
        and _get_stream_disposition(s).get("attached_pic", 0) != 1
    ]
    if not video_streams:
        raise ConversionStepError(
            "NO_VIDEO_STREAM",
            "Uploaded file does not contain a convertible video stream.",
        )

    primary_video = video_streams[0]
    video_codec = str(primary_video.get("codec_name") or "").strip().lower()
    if not video_codec or video_codec == "unknown":
        raise ConversionStepError(
            "UNSUPPORTED_VIDEO_STREAM",
            "Uploaded video stream codec could not be identified.",
        )

    width = _parse_positive_int(primary_video.get("width"))
    height = _parse_positive_int(primary_video.get("height"))
    if width is None or height is None:
        raise ConversionStepError(
            "INVALID_VIDEO_DIMENSIONS",
            "Uploaded video does not contain valid frame dimensions.",
        )

    long_edge = max(width, height)
    short_edge = min(width, height)
    if long_edge > settings.max_video_width or short_edge > settings.max_video_height:
        raise ConversionStepError(
            "RESOLUTION_EXCEEDED",
            (
                f"Video resolution ({width}x{height}) exceeds the configured maximum "
                f"({settings.max_video_width}x{settings.max_video_height})."
            ),
        )

    duration_seconds = _parse_positive_float(fmt.get("duration"))
    if duration_seconds is None:
        duration_seconds = _parse_positive_float(primary_video.get("duration"))
    if (
        duration_seconds is not None
        and duration_seconds > settings.max_media_duration_seconds
    ):
        raise ConversionStepError(
            "DURATION_EXCEEDED",
            (
                f"Media duration ({duration_seconds:.1f}s) exceeds the maximum allowed "
                f"{int(settings.max_media_duration_seconds)}s."
            ),
        )

    audio_streams = [
        s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"
    ]
    primary_audio = audio_streams[0] if audio_streams else None
    has_audio = primary_audio is not None
    audio_codec = (
        str(primary_audio.get("codec_name") or "").strip().lower() or None
        if primary_audio is not None
        else None
    )

    return ValidatedMediaInfo(
        format_name=raw_format_name[:128],
        duration_seconds=duration_seconds,
        width=width,
        height=height,
        has_audio=has_audio,
        video_codec=video_codec,
        audio_codec=audio_codec,
    )


def _parse_strict_positive_duration(value: object) -> float | None:
    parsed = _parse_positive_float(value)
    if parsed is None or parsed <= 0.0:
        return None
    return parsed


def _is_explicit_nonpositive_duration(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and value.strip().upper() in {"", "N/A"}:
        return False
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    return not math.isfinite(parsed) or parsed <= 0.0


def _validate_audio_stream_fields(stream: dict) -> tuple[str, int, int, int | None]:
    codec_name = str(stream.get("codec_name") or "").strip().lower()
    if not codec_name or codec_name == "unknown":
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            "Selected audio stream codec could not be identified.",
        )

    sample_rate = _parse_positive_int(stream.get("sample_rate"))
    if (
        sample_rate is None
        or sample_rate < MIN_AUDIO_SAMPLE_RATE_HZ
        or sample_rate > MAX_AUDIO_SAMPLE_RATE_HZ
    ):
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            (
                f"Audio sample rate must be between {MIN_AUDIO_SAMPLE_RATE_HZ} and "
                f"{MAX_AUDIO_SAMPLE_RATE_HZ} Hz."
            ),
        )

    channels = _parse_positive_int(stream.get("channels"))
    if channels is None or channels < MIN_AUDIO_CHANNELS or channels > MAX_AUDIO_CHANNELS:
        raise ConversionStepError(
            "UNSUPPORTED_AUDIO_STREAM",
            f"Audio channel count must be between {MIN_AUDIO_CHANNELS} and {MAX_AUDIO_CHANNELS}.",
        )

    bit_rate = _parse_positive_int(stream.get("bit_rate"))
    return codec_name, sample_rate, channels, bit_rate


def _get_stream_disposition(stream: dict) -> dict:
    raw = stream.get("disposition")
    return raw if isinstance(raw, dict) else {}


def _select_audio_stream(
    streams: list[object],
) -> tuple[int, dict, str, int, int, int | None, int]:
    """
    Select the default usable audio stream (or first usable audio stream) and return
    its 0-based audio-relative FFmpeg index (`0:a:<index>`), metadata, and total count.
    """
    all_audio_streams = [
        s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"
    ]
    usable_candidates = [
        (rel_idx, stream)
        for rel_idx, stream in enumerate(all_audio_streams)
        if _get_stream_disposition(stream).get("attached_pic", 0) != 1
    ]
    if not usable_candidates:
        raise ConversionStepError(
            "NO_AUDIO_STREAM",
            "Uploaded media does not contain a usable audio stream.",
        )

    default_candidates = [
        (rel_idx, stream)
        for rel_idx, stream in usable_candidates
        if _get_stream_disposition(stream).get("default") == 1
    ]
    if default_candidates:
        rel_idx, chosen = default_candidates[0]
        codec, sample_rate, channels, bit_rate = _validate_audio_stream_fields(chosen)
        return rel_idx, chosen, codec, sample_rate, channels, bit_rate, len(usable_candidates)

    first_error: ConversionStepError | None = None
    for rel_idx, stream in usable_candidates:
        try:
            codec, sample_rate, channels, bit_rate = _validate_audio_stream_fields(stream)
            return (
                rel_idx,
                stream,
                codec,
                sample_rate,
                channels,
                bit_rate,
                len(usable_candidates),
            )
        except ConversionStepError as exc:
            if first_error is None:
                first_error = exc

    assert first_error is not None
    raise first_error


def validate_audio_job_media_with_ffprobe(
    staged_file: Path,
    *,
    input_extension: str,
    settings: Settings,
    stop_event: threading.Event | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ValidatedAudioInfo:
    """
    Validate staged local audio or video upload for future audio extraction/conversion.

    Does NOT apply MP4 video resolution restrictions so 4K/8K videos with valid audio
    remain eligible for audio extraction while enforcing signature, container, stream,
    sample-rate/channel bounds, and duration safety rules.
    """
    ext = (input_extension or "").strip().lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ConversionStepError(
            "UNSUPPORTED_INPUT_FORMAT",
            "Uploaded file format is not supported for audio inspection.",
        )

    if not staged_file.exists() or staged_file.is_symlink() or not staged_file.is_file():
        raise ConversionStepError(
            "INPUT_FILE_UNAVAILABLE",
            "Uploaded media file could not be verified in staging.",
        )

    try:
        with staged_file.open("rb") as handle:
            prefix = handle.read(SIGNATURE_PREFIX_BYTES)
    except OSError as exc:
        raise ConversionStepError(
            "INPUT_FILE_UNAVAILABLE",
            "Unable to read uploaded media file in staging.",
        ) from exc

    try:
        validate_file_signature(ext, prefix)
    except MediaProbeError as exc:
        raise ConversionStepError("INVALID_MEDIA_CONTAINER", exc.message) from exc

    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if ffprobe_bin is None:
        raise ConversionStepError(
            "FFPROBE_UNAVAILABLE",
            "FFprobe is unavailable on the server.",
        )

    probe_data = _run_monitored_ffprobe(
        ffprobe_bin,
        staged_file,
        timeout_seconds=settings.ffprobe_timeout_seconds,
        stderr_max_bytes=settings.subprocess_stderr_max_bytes,
        stop_event=stop_event,
        should_cancel=should_cancel,
    )

    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Media container metadata is invalid or incomplete.",
        )

    raw_format_name = str(fmt.get("format_name") or "").strip().lower()
    format_tokens = {token.strip() for token in raw_format_name.split(",") if token.strip()}
    if not format_tokens or (format_tokens & UNSAFE_FORMAT_TOKENS):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Detected media container format is not permitted.",
        )

    expected_tokens = EXPECTED_FORMAT_TOKENS.get(ext, frozenset())
    if not (format_tokens & expected_tokens):
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Uploaded file container does not match its declared media format.",
        )

    (
        audio_stream_index,
        chosen_audio,
        audio_codec,
        sample_rate,
        channels,
        stream_bit_rate,
        audio_stream_count,
    ) = _select_audio_stream(streams)

    video_streams = [
        s
        for s in streams
        if isinstance(s, dict)
        and s.get("codec_type") == "video"
        and _get_stream_disposition(s).get("attached_pic", 0) != 1
    ]
    has_video_stream = bool(video_streams)
    if ext in AUDIO_EXTENSIONS and has_video_stream:
        # Pure audio containers carrying non-attached video streams are rejected for container integrity.
        raise ConversionStepError(
            "INVALID_MEDIA_CONTAINER",
            "Audio container unexpectedly contains a non-artwork video stream.",
        )

    container_raw_dur = fmt.get("duration")
    stream_raw_dur = chosen_audio.get("duration")
    container_duration = _parse_strict_positive_duration(container_raw_dur)
    stream_duration = _parse_strict_positive_duration(stream_raw_dur)
    explicit_invalid_dur = _is_explicit_nonpositive_duration(
        container_raw_dur
    ) or _is_explicit_nonpositive_duration(stream_raw_dur)

    for reported_duration in (container_duration, stream_duration):
        if (
            reported_duration is not None
            and reported_duration > settings.max_media_duration_seconds
        ):
            raise ConversionStepError(
                "DURATION_EXCEEDED",
                (
                    f"Media duration ({reported_duration:.1f}s) exceeds the maximum allowed "
                    f"{int(settings.max_media_duration_seconds)}s."
                ),
            )

    if container_duration is not None and stream_duration is not None:
        max_dur = max(container_duration, stream_duration)
        mismatch_limit = max(5.0, 0.25 * max_dur)
        duration_seconds: float | None = max_dur
        duration_reliable = (
            not explicit_invalid_dur
            and abs(container_duration - stream_duration) <= mismatch_limit
        )
        duration_source = "container_and_stream"
    elif container_duration is not None:
        duration_seconds = container_duration
        duration_reliable = not explicit_invalid_dur
        duration_source = "container"
    elif stream_duration is not None:
        duration_seconds = stream_duration
        duration_reliable = not explicit_invalid_dur
        duration_source = "stream"
    else:
        duration_seconds = None
        duration_reliable = False
        duration_source = "missing"

    bit_rate = stream_bit_rate or _parse_positive_int(fmt.get("bit_rate"))
    media_kind = "video" if has_video_stream else "audio"

    return ValidatedAudioInfo(
        format_name=raw_format_name[:128],
        media_kind=media_kind,
        audio_stream_index=audio_stream_index,
        audio_codec=audio_codec,
        sample_rate=sample_rate,
        channels=channels,
        duration_seconds=duration_seconds,
        duration_reliable=duration_reliable,
        duration_source=duration_source,
        bit_rate=bit_rate,
        audio_stream_count=audio_stream_count,
        has_video_stream=has_video_stream,
    )


def verify_mp4_output_with_ffprobe(
    output_file: Path,
    *,
    expect_audio: bool,
    settings: Settings,
    stop_event: threading.Event | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> int:
    """Verify generated MP4 exists, fits size cap, and holds valid H.264/AAC streams."""
    if not output_file.exists() or output_file.is_symlink() or not output_file.is_file():
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP4 output file could not be verified.",
        )

    output_size = output_file.stat().st_size
    if output_size <= 0:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP4 output file is empty.",
        )
    if output_size > settings.max_output_size_bytes:
        raise ConversionStepError(
            "OUTPUT_TOO_LARGE",
            f"Converted output exceeded maximum allowed size of {settings.max_output_size_mb} MB.",
        )

    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if ffprobe_bin is None:
        raise ConversionStepError(
            "FFPROBE_UNAVAILABLE",
            "FFprobe is unavailable for output verification.",
        )

    probe_data = _run_monitored_ffprobe(
        ffprobe_bin,
        output_file,
        timeout_seconds=settings.ffprobe_timeout_seconds,
        stderr_max_bytes=settings.subprocess_stderr_max_bytes,
        stop_event=stop_event,
        should_cancel=should_cancel,
    )

    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP4 metadata validation failed.",
        )

    format_tokens = {
        tok.strip()
        for tok in str(fmt.get("format_name") or "").lower().split(",")
        if tok.strip()
    }
    if "mp4" not in format_tokens:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted output does not match MP4 container format.",
        )

    video_streams = [
        s
        for s in streams
        if isinstance(s, dict)
        and s.get("codec_type") == "video"
        and _get_stream_disposition(s).get("attached_pic", 0) != 1
    ]
    if not video_streams or video_streams[0].get("codec_name") != "h264":
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP4 output lacks expected H.264 video stream.",
        )

    if expect_audio:
        audio_streams = [
            s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"
        ]
        if not audio_streams or audio_streams[0].get("codec_name") != "aac":
            raise ConversionStepError(
                "OUTPUT_VALIDATION_FAILED",
                "Converted MP4 output lacks expected AAC audio stream.",
            )

    return output_size


def verify_mp3_output_with_ffprobe(
    output_file: Path,
    *,
    settings: Settings,
    stop_event: threading.Event | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[int, float]:
    """
    Verify generated MP3 exists, fits size cap, holds valid container/codec/stream parameters,
    contains no video/attached_pic/subtitle/data streams, and reports reliable duration <= cap.
    """
    if not output_file.exists() or output_file.is_symlink() or not output_file.is_file():
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 output file could not be verified.",
        )

    output_size = output_file.stat().st_size
    if output_size <= 0:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 output file is empty.",
        )
    if output_size > settings.max_output_size_bytes:
        raise ConversionStepError(
            "OUTPUT_TOO_LARGE",
            f"Converted output exceeded maximum allowed size of {settings.max_output_size_mb} MB.",
        )

    try:
        with output_file.open("rb") as handle:
            prefix = handle.read(SIGNATURE_PREFIX_BYTES)
        validate_file_signature(".mp3", prefix)
    except (OSError, MediaProbeError) as exc:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 file signature validation failed.",
        ) from exc

    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    if ffprobe_bin is None:
        raise ConversionStepError(
            "FFPROBE_UNAVAILABLE",
            "FFprobe is unavailable for output verification.",
        )

    probe_data = _run_monitored_ffprobe(
        ffprobe_bin,
        output_file,
        timeout_seconds=settings.ffprobe_timeout_seconds,
        stderr_max_bytes=settings.subprocess_stderr_max_bytes,
        stop_event=stop_event,
        should_cancel=should_cancel,
    )

    fmt = probe_data.get("format")
    streams = probe_data.get("streams")
    if not isinstance(fmt, dict) or not isinstance(streams, list):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 metadata validation failed.",
        )

    raw_format_name = str(fmt.get("format_name") or "").strip().lower()
    format_tokens = {tok.strip() for tok in raw_format_name.split(",") if tok.strip()}
    if not format_tokens or (format_tokens & UNSAFE_FORMAT_TOKENS) or "mp3" not in format_tokens:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted output does not match MP3 container format.",
        )

    if len(streams) != 1 or not isinstance(streams[0], dict):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 must contain exactly one audio stream without extra streams.",
        )

    stream = streams[0]
    if (
        stream.get("codec_type") != "audio"
        or _get_stream_disposition(stream).get("attached_pic", 0) == 1
    ):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 output contains non-audio or attached artwork streams.",
        )

    codec_name = str(stream.get("codec_name") or "").strip().lower()
    if codec_name != "mp3":
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 output lacks expected MP3 audio codec.",
        )

    sample_rate = _parse_positive_int(stream.get("sample_rate"))
    if (
        sample_rate is None
        or sample_rate < MIN_AUDIO_SAMPLE_RATE_HZ
        or sample_rate > 48000
    ):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 sample rate is missing or exceeds 48,000 Hz.",
        )

    channels = _parse_positive_int(stream.get("channels"))
    if channels not in {1, 2}:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 channel count must be 1 (mono) or 2 (stereo).",
        )

    container_raw_dur = fmt.get("duration")
    stream_raw_dur = stream.get("duration")
    if _is_explicit_nonpositive_duration(container_raw_dur) or _is_explicit_nonpositive_duration(
        stream_raw_dur
    ):
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 duration metadata is invalid or non-positive.",
        )

    container_dur = _parse_strict_positive_duration(container_raw_dur)
    stream_dur = _parse_strict_positive_duration(stream_raw_dur)
    for out_dur in (container_dur, stream_dur):
        if out_dur is not None and out_dur > settings.max_media_duration_seconds:
            raise ConversionStepError(
                "DURATION_EXCEEDED",
                (
                    f"Converted MP3 duration ({out_dur:.1f}s) exceeds the maximum allowed "
                    f"{int(settings.max_media_duration_seconds)}s."
                ),
            )

    if container_dur is None and stream_dur is None:
        raise ConversionStepError(
            "OUTPUT_VALIDATION_FAILED",
            "Converted MP3 duration could not be verified.",
        )

    if container_dur is not None and stream_dur is not None:
        verified_duration = max(container_dur, stream_dur)
        mismatch_limit = max(5.0, 0.25 * verified_duration)
        if abs(container_dur - stream_dur) > mismatch_limit:
            raise ConversionStepError(
                "OUTPUT_VALIDATION_FAILED",
                "Converted MP3 container and stream durations are inconsistent.",
            )
    else:
        verified_duration = container_dur if container_dur is not None else stream_dur
        assert verified_duration is not None

    return output_size, verified_duration


def _run_monitored_ffmpeg_to_output(
    *,
    job_id: str,
    cmd: list[str],
    tmp_output: Path,
    output_ext: str,
    progress_duration_seconds: float | None,
    total_work_cap_bytes: int,
    failure_message: str,
    timeout_message: str,
    verify_fn: Callable[[Path], tuple[int, float | None]],
    settings: Settings,
    stop_event: threading.Event,
    should_cancel: Callable[[], bool],
    on_progress: Callable[[int], None],
) -> CompletedConversionOutput:
    work_root = _ensure_safe_subdir(settings.storage_dir, settings.work_dir, "work")
    job_work_dir = work_root / f"mfjob_{job_id}"
    if job_work_dir.is_symlink():
        raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job work directory.")
    if job_work_dir.exists():
        shutil.rmtree(job_work_dir, ignore_errors=True)
    job_work_dir.mkdir(parents=True, exist_ok=True)
    if not job_work_dir.resolve().is_relative_to(work_root):
        shutil.rmtree(job_work_dir, ignore_errors=True)
        raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job work path.")

    if not tmp_output.parent.resolve().is_relative_to(job_work_dir.resolve()):
        shutil.rmtree(job_work_dir, ignore_errors=True)
        raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid temporary output path.")

    try:
        try:
            proc = _popen_isolated(cmd)
        except OSError as exc:
            raise ConversionStepError(
                "FFMPEG_EXECUTION_FAILED",
                "Unable to start FFmpeg conversion subprocess.",
            ) from exc

        stderr_buf = bytearray()
        progress_lock = threading.Lock()
        latest_progress = {"pct": 0}

        def _read_progress_stdout() -> None:
            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, b""):
                    text_line = raw_line.decode("utf-8", errors="replace")
                    parsed = parse_ffmpeg_progress_line(text_line)
                    if parsed is None:
                        continue
                    key, val = parsed
                    out_us = parse_out_time_microseconds(key, val)
                    if out_us is None:
                        continue
                    pct = compute_progress_percent(out_us, progress_duration_seconds)
                    if pct is None:
                        continue
                    with progress_lock:
                        if pct > latest_progress["pct"]:
                            latest_progress["pct"] = pct
            except (OSError, ValueError):
                pass

        t_out = threading.Thread(target=_read_progress_stdout, daemon=True)
        t_err = threading.Thread(
            target=_drain_stream_bounded,
            args=(proc.stderr, settings.subprocess_stderr_max_bytes, stderr_buf),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + settings.conversion_timeout_seconds
        last_cancel_check = 0.0
        last_emitted_pct = 0
        last_progress_emit = time.monotonic()

        try:
            while proc.poll() is None:
                now_mono = time.monotonic()

                if stop_event.is_set():
                    _terminate_and_reap_sync(proc)
                    raise ConversionInterruptedError("Shutdown interrupted FFmpeg conversion.")

                max_single_file, total_work_bytes = _measure_dir_stats_bytes(job_work_dir)
                if (
                    max_single_file > settings.max_output_size_bytes
                    or total_work_bytes > total_work_cap_bytes
                ):
                    _terminate_and_reap_sync(proc)
                    raise ConversionStepError(
                        "OUTPUT_TOO_LARGE",
                        (
                            f"Converted output exceeded maximum allowed size of "
                            f"{settings.max_output_size_mb} MB."
                        ),
                    )

                if now_mono >= deadline:
                    _terminate_and_reap_sync(proc)
                    raise ConversionStepError("CONVERSION_TIMEOUT", timeout_message)

                if (now_mono - last_cancel_check) >= 0.25:
                    last_cancel_check = now_mono
                    if should_cancel():
                        _terminate_and_reap_sync(proc)
                        raise ConversionCancelledError()

                with progress_lock:
                    current_pct = latest_progress["pct"]
                if current_pct > last_emitted_pct and (
                    (current_pct - last_emitted_pct) >= 2
                    or (now_mono - last_progress_emit) >= 0.75
                ):
                    last_emitted_pct = current_pct
                    last_progress_emit = now_mono
                    on_progress(current_pct)

                time.sleep(0.05)

            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
        finally:
            if proc.poll() is None:
                _terminate_and_reap_sync(proc)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)

        with progress_lock:
            final_pct = latest_progress["pct"]
        if final_pct > last_emitted_pct:
            on_progress(final_pct)

        if should_cancel():
            raise ConversionCancelledError()

        if proc.returncode != 0:
            logger.warning(
                "ffmpeg_conversion_failed",
                extra={"job_id": job_id, "returncode": proc.returncode},
            )
            raise ConversionStepError("FFMPEG_EXECUTION_FAILED", failure_message)

        output_size, verified_duration = verify_fn(tmp_output)

        if should_cancel():
            raise ConversionCancelledError()

        outputs_root = _ensure_safe_subdir(settings.storage_dir, settings.outputs_dir, "outputs")
        job_output_dir = outputs_root / job_id
        if job_output_dir.is_symlink():
            raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job output directory.")
        job_output_dir.mkdir(parents=True, exist_ok=True)
        final_output = job_output_dir / f"{uuid.uuid4().hex}{output_ext}"
        if not final_output.resolve().is_relative_to(outputs_root):
            shutil.rmtree(job_output_dir, ignore_errors=True)
            raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job output path.")

        os.replace(tmp_output, final_output)
        return CompletedConversionOutput(
            relative_output_path=f"outputs/{job_id}/{final_output.name}",
            output_size_bytes=output_size,
            verified_duration_seconds=verified_duration,
        )
    finally:
        shutil.rmtree(job_work_dir, ignore_errors=True)


def execute_mp4_conversion_job(
    *,
    job_id: str,
    input_file: Path,
    validated: ValidatedMediaInfo,
    quality_preset: str,
    settings: Settings,
    stop_event: threading.Event,
    should_cancel: Callable[[], bool],
    on_progress: Callable[[int], None],
) -> CompletedConversionOutput:
    """
    Convert validated local video to H.264/AAC MP4 in a per-job work directory,
    reporting real progress, enforcing live size/timeout limits, verifying output,
    and atomically promoting to `storage/outputs/{job_id}/`.
    """
    if input_file.is_symlink() or not input_file.is_file():
        raise ConversionStepError("INPUT_FILE_UNAVAILABLE", "Input media path is invalid or unsafe.")

    tooling = get_tooling_readiness(settings)
    ffmpeg_bin = resolve_executable(settings.ffmpeg_path)
    if not tooling["ffmpeg"] or ffmpeg_bin is None or not tooling["mp4_conversion"]:
        raise ConversionStepError(
            "FFMPEG_UNAVAILABLE",
            "FFmpeg with H.264 (libx264) and AAC support is unavailable on the server.",
        )

    work_root = _ensure_safe_subdir(settings.storage_dir, settings.work_dir, "work")
    tmp_output = work_root / f"mfjob_{job_id}" / f"{uuid.uuid4().hex}.mp4"
    cmd = build_ffmpeg_mp4_command(
        ffmpeg_bin,
        input_file,
        tmp_output,
        quality_preset=quality_preset,
        has_audio=validated.has_audio,
        ffmpeg_threads=settings.ffmpeg_threads,
    )
    faststart_cap = (settings.max_output_size_bytes * 2) + (4 * 1024 * 1024)

    return _run_monitored_ffmpeg_to_output(
        job_id=job_id,
        cmd=cmd,
        tmp_output=tmp_output,
        output_ext=".mp4",
        progress_duration_seconds=validated.duration_seconds,
        total_work_cap_bytes=faststart_cap,
        failure_message="FFmpeg could not convert the uploaded video into MP4.",
        timeout_message="MP4 conversion exceeded the configured maximum runtime limit.",
        verify_fn=lambda tmp_out: (
            verify_mp4_output_with_ffprobe(
                tmp_out,
                expect_audio=validated.has_audio,
                settings=settings,
                stop_event=stop_event,
                should_cancel=should_cancel,
            ),
            validated.duration_seconds,
        ),
        settings=settings,
        stop_event=stop_event,
        should_cancel=should_cancel,
        on_progress=on_progress,
    )


def execute_mp3_conversion_job(
    *,
    job_id: str,
    input_file: Path,
    validated: ValidatedAudioInfo,
    quality_preset: str,
    settings: Settings,
    stop_event: threading.Event,
    should_cancel: Callable[[], bool],
    on_progress: Callable[[int], None],
) -> CompletedConversionOutput:
    """
    Convert validated local audio/video input to CBR MP3 (`libmp3lame`) inside a per-job
    work directory with 1x live size cap, unconditional wall-clock timeout, mandatory
    post-conversion FFprobe output verification, and atomic promotion.
    """
    if input_file.is_symlink() or not input_file.is_file():
        raise ConversionStepError("INPUT_FILE_UNAVAILABLE", "Input media path is invalid or unsafe.")

    preset_cfg = MP3_QUALITY_PRESETS.get(quality_preset)
    if preset_cfg is None:
        raise ConversionStepError("INVALID_QUALITY_PRESET", "Unsupported quality preset.")

    tooling = get_tooling_readiness(settings)
    ffmpeg_bin = resolve_executable(settings.ffmpeg_path)
    if not tooling["ffmpeg"] or ffmpeg_bin is None or not tooling["mp3_conversion"]:
        raise ConversionStepError(
            "FFMPEG_UNAVAILABLE",
            "FFmpeg with MP3 (libmp3lame/mp3) support is unavailable on the server.",
        )

    target_sample_rate = select_mp3_sample_rate(validated.sample_rate)
    target_channels = select_mp3_channels(validated.channels)

    if validated.duration_reliable and validated.duration_seconds is not None:
        bitrate_kbps = int(preset_cfg["bitrate_kbps"])  # type: ignore[arg-type]
        estimated_bytes = estimate_mp3_output_bytes(validated.duration_seconds, bitrate_kbps)
        if estimated_bytes > settings.max_output_size_bytes:
            raise ConversionStepError(
                "OUTPUT_TOO_LARGE",
                (
                    f"Estimated MP3 output size exceeds maximum allowed size of "
                    f"{settings.max_output_size_mb} MB."
                ),
            )

    work_root = _ensure_safe_subdir(settings.storage_dir, settings.work_dir, "work")
    tmp_output = work_root / f"mfjob_{job_id}" / f"{uuid.uuid4().hex}.mp3"
    cmd = build_ffmpeg_mp3_command(
        ffmpeg_bin,
        input_file,
        tmp_output,
        audio_stream_index=validated.audio_stream_index,
        quality_preset=quality_preset,
        target_sample_rate=target_sample_rate,
        target_channels=target_channels,
        ffmpeg_threads=settings.ffmpeg_threads,
    )

    progress_duration = validated.duration_seconds if validated.duration_reliable else None

    return _run_monitored_ffmpeg_to_output(
        job_id=job_id,
        cmd=cmd,
        tmp_output=tmp_output,
        output_ext=".mp3",
        progress_duration_seconds=progress_duration,
        total_work_cap_bytes=settings.max_output_size_bytes,
        failure_message="FFmpeg could not convert the uploaded media into MP3.",
        timeout_message="MP3 conversion exceeded the configured maximum runtime limit.",
        verify_fn=lambda tmp_out: verify_mp3_output_with_ffprobe(
            tmp_out,
            settings=settings,
            stop_event=stop_event,
            should_cancel=should_cancel,
        ),
        settings=settings,
        stop_event=stop_event,
        should_cancel=should_cancel,
        on_progress=on_progress,
    )
