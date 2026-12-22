import json
import os
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent
DEFAULT_STORAGE_DIR = PROJECT_ROOT / "storage"


class Settings(BaseSettings):
    """Centralized backend configuration loaded from environment and optional .env."""

    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Mediflow API"
    app_service_name: str = "Mediflow Backend"
    app_description: str = "Media inspection and job foundation API"
    app_version: str = "0.3.0"
    environment: str = "development"

    api_host: str = "127.0.0.1"
    api_port: int = 8000

    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
    )

    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"

    max_upload_size_mb: int = Field(default=200, ge=1, le=2048)
    multipart_overhead_bytes: int = Field(default=1024 * 1024, ge=4096, le=10 * 1024 * 1024)
    upload_chunk_size_bytes: int = Field(default=1024 * 1024, ge=65536)
    storage_dir: Path = DEFAULT_STORAGE_DIR
    staging_orphan_max_age_seconds: int = Field(default=3600, ge=60, le=86400)

    # M6.2 SQLite job persistence, ownership cookie, and bounded worker settings
    database_url: str | None = None
    client_cookie_name: str = "mediflow_client_id"
    client_cookie_max_age_seconds: int = Field(default=7 * 24 * 3600, ge=300, le=365 * 24 * 3600)
    cookie_secure: bool | None = None
    job_output_ttl_minutes: int = Field(default=60, ge=5, le=10080)

    worker_concurrency: int = Field(default=1, ge=1, le=16)
    worker_queue_max_size: int = Field(default=20, ge=1, le=500)
    worker_max_pending_jobs: int = Field(default=50, ge=1, le=5000)
    worker_dispatch_interval_seconds: float = Field(default=0.25, ge=0.05, le=10.0)

    # M6.3 Secure MP4 conversion engine limits
    max_media_duration_seconds: float = Field(default=600.0, ge=1.0, le=7200.0)
    max_video_width: int = Field(default=1920, ge=64, le=7680)
    max_video_height: int = Field(default=1080, ge=64, le=4320)
    max_output_size_mb: int = Field(default=250, ge=1, le=4096)
    conversion_timeout_seconds: float = Field(default=300.0, ge=5.0, le=3600.0)
    ffmpeg_threads: int = Field(default=2, ge=0, le=16)
    subprocess_stderr_max_bytes: int = Field(default=16384, ge=1024, le=131072)

    ffprobe_timeout_seconds: float = Field(default=15.0, ge=1.0, le=120.0)
    ffprobe_max_concurrent: int = Field(default=2, ge=1, le=32)
    ffprobe_queue_timeout_seconds: float = Field(default=2.0, ge=0.05, le=30.0)

    youtube_oembed_timeout_seconds: float = Field(default=5.0, ge=1.0, le=30.0)
    youtube_oembed_max_bytes: int = Field(default=65536, ge=1024, le=1048576)
    youtube_max_concurrent: int = Field(default=5, ge=1, le=64)
    youtube_queue_timeout_seconds: float = Field(default=2.0, ge=0.05, le=30.0)

    # Per-process development rate limiter (not a multi-worker production limit)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_media_probe_max: int = Field(default=20, ge=1, le=10000)
    rate_limit_youtube_max: int = Field(default=30, ge=1, le=10000)
    rate_limit_jobs_max: int = Field(default=20, ge=1, le=10000)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: object) -> list[str]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                origins = [str(origin).strip() for origin in parsed if str(origin).strip()]
            else:
                origins = [origin.strip() for origin in stripped.split(",") if origin.strip()]
        elif isinstance(value, (list, tuple, set)):
            origins = [str(origin).strip() for origin in value if str(origin).strip()]
        else:
            raise ValueError("CORS_ORIGINS must be a comma-separated string or list of origins.")

        if "*" in origins:
            raise ValueError("Wildcard '*' cannot be used in CORS_ORIGINS with cookie-authenticated endpoints.")
        return origins

    @field_validator("storage_dir", mode="before")
    @classmethod
    def parse_storage_dir(cls, value: object) -> Path:
        if isinstance(value, Path):
            return value
        if isinstance(value, str) and value.strip():
            raw_path = Path(value.strip())
            return raw_path if raw_path.is_absolute() else (PROJECT_ROOT / raw_path).resolve()
        return DEFAULT_STORAGE_DIR

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    @property
    def max_output_size_bytes(self) -> int:
        return self.max_output_size_mb * 1024 * 1024

    @property
    def max_probe_request_body_bytes(self) -> int:
        """Total HTTP multipart body limit: file limit + bounded multipart framing overhead."""
        return self.max_upload_size_bytes + self.multipart_overhead_bytes

    @property
    def temp_staging_dir(self) -> Path:
        return self.storage_dir / "temp"

    @property
    def inputs_dir(self) -> Path:
        return self.storage_dir / "inputs"

    @property
    def work_dir(self) -> Path:
        return self.storage_dir / "work"

    @property
    def outputs_dir(self) -> Path:
        return self.storage_dir / "outputs"

    @property
    def database_path(self) -> Path:
        return self.storage_dir / "mediflow.db"

    @property
    def effective_database_url(self) -> str:
        if self.database_url and self.database_url.strip():
            return self.database_url.strip()
        return f"sqlite:///{self.database_path.resolve().as_posix()}"


def resolve_executable(configured_command: str) -> str | None:
    """Locate a configured executable path or command on PATH without raising."""
    candidate = (configured_command or "").strip()
    if not candidate:
        return None

    has_separator = ("/" in candidate) or ("\\" in candidate) or Path(candidate).is_absolute()
    if has_separator:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None

    return shutil.which(candidate)


def _probe_mp4_capabilities(ffmpeg_bin: str) -> bool:
    """Verify H.264 encoder (libx264), AAC encoder, and MP4 muxer cleanly without shell."""
    import subprocess

    try:
        enc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        mux = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-muxers"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False

    if enc.returncode != 0 or mux.returncode != 0:
        return False

    has_libx264 = any(
        line.strip().split()[:2][1:] == ["libx264"]
        for line in enc.stdout.splitlines()
        if "libx264" in line
    )
    has_aac = any(
        len(parts := line.strip().split()) >= 2 and parts[1] == "aac"
        for line in enc.stdout.splitlines()
        if "aac" in line
    )
    has_mp4_muxer = any(
        len(parts := line.strip().split()) >= 2 and parts[1] == "mp4"
        for line in mux.stdout.splitlines()
        if "mp4" in line
    )
    return has_libx264 and has_aac and has_mp4_muxer


@lru_cache(maxsize=8)
def _cached_mp4_capability(ffmpeg_bin: str) -> bool:
    return _probe_mp4_capabilities(ffmpeg_bin)


def get_tooling_readiness(settings: Settings) -> dict[str, object]:
    """Check availability of optional media tools and MP4 conversion codecs safely without paths."""
    ffmpeg_bin = resolve_executable(settings.ffmpeg_path)
    ffprobe_bin = resolve_executable(settings.ffprobe_path)
    ffmpeg_ready = ffmpeg_bin is not None
    ffprobe_ready = ffprobe_bin is not None
    mp4_ready = bool(ffmpeg_bin and ffprobe_ready and _cached_mp4_capability(ffmpeg_bin))

    return {
        "ffmpeg": ffmpeg_ready,
        "ffprobe": ffprobe_ready,
        "mp4_conversion": mp4_ready,
    }


@lru_cache
def get_settings() -> Settings:
    return Settings()
