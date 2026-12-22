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
    EXPECTED_FORMAT_TOKENS,
    UNSAFE_FORMAT_TOKENS,
    VIDEO_EXTENSIONS,
    _parse_positive_float,
    _parse_positive_int,
)

logger = logging.getLogger("mediflow.conversion")

FFPROBE_STDOUT_MAX_BYTES = 1024 * 1024
OUT_TIME_RE = re.compile(r"^(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)$")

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
class CompletedConversionOutput:
    relative_output_path: str
    output_size_bytes: int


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
        and (s.get("disposition") or {}).get("attached_pic", 0) != 1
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
        and (s.get("disposition") or {}).get("attached_pic", 0) != 1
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
    tooling = get_tooling_readiness(settings)
    ffmpeg_bin = resolve_executable(settings.ffmpeg_path)
    if not tooling["ffmpeg"] or ffmpeg_bin is None or not tooling["mp4_conversion"]:
        raise ConversionStepError(
            "FFMPEG_UNAVAILABLE",
            "FFmpeg with H.264 (libx264) and AAC support is unavailable on the server.",
        )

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

    tmp_output = job_work_dir / f"{uuid.uuid4().hex}.mp4"
    cmd = build_ffmpeg_mp4_command(
        ffmpeg_bin,
        input_file,
        tmp_output,
        quality_preset=quality_preset,
        has_audio=validated.has_audio,
        ffmpeg_threads=settings.ffmpeg_threads,
    )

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
                    pct = compute_progress_percent(out_us, validated.duration_seconds)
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
                faststart_cap = (settings.max_output_size_bytes * 2) + (4 * 1024 * 1024)
                if (
                    max_single_file > settings.max_output_size_bytes
                    or total_work_bytes > faststart_cap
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
                    raise ConversionStepError(
                        "CONVERSION_TIMEOUT",
                        "MP4 conversion exceeded the configured maximum runtime limit.",
                    )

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
            raise ConversionStepError(
                "FFMPEG_EXECUTION_FAILED",
                "FFmpeg could not convert the uploaded video into MP4.",
            )

        output_size = verify_mp4_output_with_ffprobe(
            tmp_output,
            expect_audio=validated.has_audio,
            settings=settings,
            stop_event=stop_event,
            should_cancel=should_cancel,
        )

        if should_cancel():
            raise ConversionCancelledError()

        outputs_root = _ensure_safe_subdir(settings.storage_dir, settings.outputs_dir, "outputs")
        job_output_dir = outputs_root / job_id
        if job_output_dir.is_symlink():
            raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job output directory.")
        job_output_dir.mkdir(parents=True, exist_ok=True)
        final_output = job_output_dir / f"{uuid.uuid4().hex}.mp4"
        if not final_output.resolve().is_relative_to(outputs_root):
            shutil.rmtree(job_output_dir, ignore_errors=True)
            raise ConversionStepError("STORAGE_CONFIGURATION_ERROR", "Invalid job output path.")

        os.replace(tmp_output, final_output)
        return CompletedConversionOutput(
            relative_output_path=f"outputs/{job_id}/{final_output.name}",
            output_size_bytes=output_size,
        )
    finally:
        shutil.rmtree(job_work_dir, ignore_errors=True)
